import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from taskwatch.job_cli import main
from taskwatch.jobs import Jobs, decode_job, load_job_config
from taskwatch.state import RecordError
from tests.git_fixture import git, make_repo
from tests.spec_fixture import VALID_SPEC


def payload(tmp_path: Path, receipt="message:1") -> dict:
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    intent = source / "intent.md"
    spec = source / "spec.md"
    intent.write_text("Approved synthetic intent", encoding="utf-8")
    spec.write_text("Synthetic deliverable specification", encoding="utf-8")
    return {
        "receipt_key": receipt,
        "approval_source": "message-1",
        "approval_scope": "local files",
        "prompt": "Preserve this full original prompt",
        "review": "source",
        "target": str(source),
        "intent": str(intent),
        "spec": str(spec),
        "outputs": ["result.txt"],
        "check_command": ["true"],
        "checklist": "checklist.json",
        "progress": "progress.md",
    }


@pytest.mark.parametrize(
    "outputs,error",
    [
        (["design.md"], "choices.json"),
        (["nested/choices.json"], "choices.json"),
        (["../choices.json"], "stay in the workspace"),
        ([42], "outputs needs nonempty strings"),
        ("choices.json", "outputs must be"),
    ],
)
def test_design_rejects_incomplete_outputs_before_copy(tmp_path, outputs, error):
    jobs = Jobs(tmp_path / "root")
    data = _code_payload(tmp_path, "design", review="design", outputs=outputs)
    with pytest.raises(ValueError, match=error):
        jobs.submit(data)
    assert not jobs.load()
    assert not (jobs.state.dir / "jobs").exists()
    assert data["outputs"] == outputs


@pytest.mark.parametrize("output", ["choices.json", "./choices.json"])
def test_design_root_output_and_receipt_replay(tmp_path, output):
    jobs = Jobs(tmp_path / "root")
    data = _code_payload(tmp_path, "design", review="design", outputs=["design.md", output])
    first = jobs.submit(data)
    assert first.outputs == ("design.md", output)
    Path(data["intent"]).unlink()
    repeated = jobs.submit({**data, "outputs": ["design.md"]})
    assert repeated == first
    assert Path(first.intent).is_file()
    assert list(jobs.load()) == [first.id]


def test_design_with_dot_slash_choices_still_passes_the_end_check(tmp_path):
    from taskwatch.job_runner import _brief_problems

    jobs = Jobs(tmp_path / "root")
    job = jobs.submit(
        _code_payload(tmp_path, "design", review="design", outputs=["./choices.json"]), 10
    )
    problems = _brief_problems(jobs, job, tmp_path, tmp_path)
    assert not any("must be listed in outputs" in problem for problem in problems)


def test_review_only_design_does_not_require_worker_outputs(tmp_path):
    jobs = Jobs(tmp_path / "root")
    data = payload(tmp_path)
    for key in ("outputs", "check_command", "checklist", "progress"):
        del data[key]
    data.update(review="design", review_target={"files": ["intent.md"]})
    job = jobs.submit(data)
    assert job.outputs == ("intent.md",)
    assert job.review_target == {"files": ("intent.md",)}


def test_idempotent_submit_copies_inputs_and_preserves_original(tmp_path):
    jobs = Jobs(tmp_path / "root")
    data = payload(tmp_path)
    first = jobs.submit(data, 10)
    Path(data["intent"]).write_text("Changed after receipt", encoding="utf-8")
    repeated = jobs.submit({"receipt_key": data["receipt_key"]}, 20)
    assert repeated == first
    assert first.prompt == data["prompt"]
    assert Path(first.intent).read_text() == "Approved synthetic intent"
    for name, digest in first.input_hashes.items():
        assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == digest
    index = json.loads((jobs.state.dir / "jobs-store.json").read_text())
    assert index["receipts"] == {first.id: first.receipt_key}


def test_concurrent_receipt_has_one_durable_identity(tmp_path):
    data = payload(tmp_path)
    root = tmp_path / "root"
    with ThreadPoolExecutor(max_workers=4) as pool:
        identifiers = list(pool.map(lambda _: Jobs(root).submit(data).id, range(8)))
    assert len(set(identifiers)) == 1
    assert len(Jobs(root).load()) == 1


def test_corrupt_committed_record_blocks_reads_and_new_submit(tmp_path):
    jobs = Jobs(tmp_path / "root")
    job = jobs.submit(payload(tmp_path), 10)
    path = jobs.folder(job) / "state.json"
    data = json.loads(path.read_text())
    data["job"]["stage"] = "deliver_pending"
    path.write_text(json.dumps(data) + "\n")
    with pytest.raises(RecordError, match="corrupt"):
        jobs.load()
    with pytest.raises(RecordError):
        jobs.submit(payload(tmp_path, "message:2"), 20)


def test_torn_tail_preserves_receipt_and_is_repaired_before_append(tmp_path):
    jobs = Jobs(tmp_path / "root")
    first = jobs.submit(payload(tmp_path), 10)
    path = jobs.state.dir / "job-changes.jsonl"
    with path.open("ab") as handle:
        handle.write(b'{"version":2,"generation":')
    assert jobs.load()[first.id] == first
    jobs.submit(payload(tmp_path, "message:2"), 20)
    assert len(jobs.load()) == 2
    assert len(list(path.parent.glob("job-changes.jsonl.torn-*"))) == 1


def test_changed_copied_input_is_not_accepted(tmp_path):
    jobs = Jobs(tmp_path / "root")
    job = jobs.submit(payload(tmp_path), 10)
    Path(job.spec).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="hash"):
        jobs.verify_inputs(job)


@pytest.mark.parametrize(
    "field,value",
    [
        ("outputs", ["../escape"]),
        ("checklist", "/placeholder/checklist.json"),
        ("check_command", []),
        ("approval_required", "yes"),
        ("expected_wait_seconds", -1),
    ],
)
def test_submit_refuses_unsafe_or_incomplete_contract(tmp_path, field, value):
    jobs = Jobs(tmp_path / "root")
    data = payload(tmp_path)
    data[field] = value
    with pytest.raises(ValueError):
        jobs.submit(data)
    assert jobs.load() == {}


def test_standalone_init_and_submit_without_hermes(tmp_path, capsys):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    assert load_job_config(root).slots == 2
    file = tmp_path / "job.json"
    file.write_text(json.dumps(payload(tmp_path)), encoding="utf-8")
    assert main(["--root", str(root), "submit", str(file)]) == 0
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert Jobs(root).load()[receipt["id"]].stage == "queued"


@pytest.mark.parametrize(
    "change",
    [
        {"approval_required": 0},
        {"input_hashes": {}},
        {"outputs": []},
        {"check_command": [None]},
    ],
)
def test_valid_checksum_does_not_allow_invalid_job_schema(tmp_path, change):
    jobs = Jobs(tmp_path / "root")
    job = jobs.submit(payload(tmp_path), 10)
    data = {**job.to_json(), **change}
    content = {"revision": 1, "job": data}
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    row = {"version": 2, **content, "sha256": hashlib.sha256(encoded).hexdigest()}
    path = jobs.folder(job) / "state.json"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises(RecordError):
        jobs.load()


def test_repeated_approval_wait_preserves_queued_resume_step(tmp_path, capsys):
    root = tmp_path / "root"
    jobs = Jobs(root)
    job = jobs.submit(payload(tmp_path), 10)
    job = replace(job, stage="queued", resume_stage="review", attempt=3)
    jobs.save(job, 11)
    for action in ("wait", "approve", "wait", "approve"):
        assert main(["--root", str(root), action, job.id, "--reason", "message-2"]) == 0
    current = jobs.load()[job.id]
    assert (current.stage, current.resume_stage, current.attempt) == (
        "queued",
        "review",
        3,
    )


def test_approval_records_exact_replacement_scope(tmp_path, capsys):
    root = tmp_path / "root"
    jobs = Jobs(root)
    job = jobs.submit(payload(tmp_path), 10)
    assert main(["--root", str(root), "wait", job.id, "--reason", "Need target write"]) == 0
    assert (
        main(
            [
                "--root",
                str(root),
                "approve",
                job.id,
                "--reason",
                "message-2",
                "--scope",
                "Write only the approved target",
            ]
        )
        == 0
    )
    current = jobs.load()[job.id]
    assert current.approval_source.startswith("message-1\nGate ")
    assert current.approval_source.endswith(": message-2")
    assert current.approval_scope == "Write only the approved target"
    assert current.stage == "queued"


@pytest.mark.parametrize(
    "old,new",
    [("code", "code"), ("design", "design"), ("document", "source"), ("research", "source")],
)
def test_record_written_with_the_old_kind_field_still_loads(tmp_path, old, new):
    jobs = Jobs(tmp_path / "root")
    job = Jobs(tmp_path / "donor").submit(payload(tmp_path), 10)
    data = {key: value for key, value in job.to_json().items() if key != "review"}
    data["kind"] = old
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    row = {"version": 1, "job": data, "sha256": hashlib.sha256(encoded).hexdigest()}
    path = jobs.state.dir / "jobs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert jobs.load()[job.id].review == new


def test_watch_subcommand_is_rejected(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--root", str(tmp_path / "root"), "watch", "x"])
    assert exc.value.code == 2


def test_new_submission_with_kind_is_refused_and_names_review(tmp_path):
    jobs = Jobs(tmp_path / "root")
    data = payload(tmp_path)
    data["kind"] = data.pop("review")
    with pytest.raises(ValueError, match="`review`"):
        jobs.submit(data)
    assert jobs.load() == {}


def test_submission_refuses_the_retired_review_values(tmp_path):
    jobs = Jobs(tmp_path / "root")
    data = payload(tmp_path)
    data["review"] = "research"
    with pytest.raises(ValueError, match="code, design, or source"):
        jobs.submit(data)


def _code_payload(tmp_path: Path, receipt: str, **extra: object) -> dict:
    data = payload(tmp_path, receipt)
    Path(data["spec"]).write_text(VALID_SPEC, encoding="utf-8")
    return {**data, "review": "code", **extra}


def test_submit_resolves_receipt_keys_in_predecessors_and_base(tmp_path):
    root = tmp_path / "root"
    jobs = Jobs(root)
    first = jobs.submit(_code_payload(tmp_path, "msg-1:1"), 10)
    second = jobs.submit(
        _code_payload(
            tmp_path,
            "msg-1:2",
            predecessors=["msg-1:1"],
            base="@msg-1:1",
        ),
        20,
    )
    third = jobs.submit(
        _code_payload(
            tmp_path,
            "msg-1:3",
            predecessors=[first.id, "msg-1:2"],
            base="@msg-1:2",
        ),
        30,
    )
    assert second.predecessors == (first.id,)
    assert second.base == f"taskwatch/{first.id[:8]}"
    assert second.base_predecessor == first.id
    assert third.predecessors == (first.id, second.id)
    assert third.base == f"taskwatch/{second.id[:8]}"
    reloaded = jobs.load()
    assert reloaded[second.id].predecessors == (first.id,)
    assert reloaded[second.id].base == f"taskwatch/{first.id[:8]}"
    assert reloaded[second.id].base_predecessor == first.id


@pytest.mark.parametrize("stage", ["deliver_pending", "done"])
def test_receipt_submission_compares_public_text_with_landed_commit_not_retained_branch(
    tmp_path, stage
):
    repo = make_repo(tmp_path)
    jobs = Jobs(tmp_path / "root")
    predecessor = jobs.submit(
        _code_payload(
            tmp_path,
            "predecessor",
            target=str(repo),
            land=True,
            public_text=[{"id": "result", "base": "HEAD"}],
        )
    )
    parent = git(repo, "rev-parse", "HEAD")
    (repo / "out.txt").write_text("approved result\n", encoding="utf-8")
    git(repo, "commit", "-am", "approved result")
    reviewed = git(repo, "rev-parse", "HEAD")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    landed = git(repo, "commit-tree", tree, "-p", parent, "-m", "landed result")
    branch = "taskwatch/predecessor"
    git(repo, "branch", branch, reviewed)
    jobs.save(
        replace(
            predecessor,
            stage=stage,
            branch=branch,
            land_state={
                "S": landed,
                "T": tree,
                "tree_verified": True,
                "install": {"status": "disabled"},
            },
        ),
        2000,
    )
    successor = jobs.submit(
        _code_payload(
            tmp_path,
            "successor",
            target=str(repo),
            base="@predecessor",
            public_text=[{"id": "result", "base": landed}],
        )
    )
    assert reviewed != landed
    assert git(repo, "rev-parse", branch) == reviewed
    assert successor.base == landed
    assert successor.base_predecessor == predecessor.id
    assert successor.public_text[0]["base"] == landed
    with pytest.raises(ValueError, match="effective job base"):
        jobs.submit(
            _code_payload(
                tmp_path,
                "partial-successor",
                target=str(repo),
                base="@predecessor",
                public_text=[{"id": "result", "base": reviewed}],
            )
        )


def test_submit_receipt_base_uses_configured_branch_prefix_and_rejects_unknown_tokens(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    cfg_path = root / "taskwatch" / "jobs-config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["branch_prefix"] = "work/"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    jobs = Jobs(root)
    source_job = jobs.submit(payload(tmp_path, "msg-1:src"), 10)
    code_job = jobs.submit(_code_payload(tmp_path, "msg-1:code"), 20)
    stacked = jobs.submit(
        _code_payload(
            tmp_path,
            "msg-1:next",
            predecessors=["msg-1:src", "msg-1:code"],
            base="@msg-1:code",
        ),
        30,
    )
    assert stacked.predecessors == (source_job.id, code_job.id)
    assert stacked.base == f"work/{code_job.id[:8]}"
    with pytest.raises(ValueError, match="unknown predecessors: msg-1:missing"):
        jobs.submit(_code_payload(tmp_path, "msg-1:bad1", predecessors=["msg-1:missing"]), 40)
    with pytest.raises(ValueError, match="unknown receipt key in base: @msg-1:missing"):
        jobs.submit(_code_payload(tmp_path, "msg-1:bad2", base="@msg-1:missing"), 40)
    with pytest.raises(ValueError, match="not a code job"):
        jobs.submit(_code_payload(tmp_path, "msg-1:bad3", base="@msg-1:src"), 40)


# --- max_reviews and the review cycle -------------------------------------------------------


def host_config(root: Path, **extra) -> Path:
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    data = {**json.loads(path.read_text(encoding="utf-8")), **extra}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_init_writes_the_default_and_the_loader_reads_it(tmp_path):
    root = tmp_path / "root"
    path = host_config(root)
    assert json.loads(path.read_text(encoding="utf-8"))["max_reviews"] == 3
    assert load_job_config(root).max_reviews == 3
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "worker_mode" not in data and "worker_command" not in data
    assert load_job_config(root).worker_mode == "rpc"
    assert load_job_config(root).worker_command is None


def test_private_tmp_is_on_when_the_init_draft_omits_it(tmp_path):
    root = tmp_path / "root"
    path = host_config(root)
    assert "private_tmp" not in json.loads(path.read_text(encoding="utf-8"))
    assert load_job_config(root).private_tmp is True


def test_private_tmp_can_be_turned_off(tmp_path):
    root = tmp_path / "root"
    host_config(root, private_tmp=False)
    assert load_job_config(root).private_tmp is False


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_a_private_tmp_that_is_not_a_boolean_is_a_config_error(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, private_tmp=value)
    with pytest.raises(ValueError, match="private_tmp"):
        load_job_config(root)


def test_land_base_update_is_on_when_the_init_draft_omits_it(tmp_path):
    root = tmp_path / "root"
    path = host_config(root)
    assert "land_base_update" not in json.loads(path.read_text(encoding="utf-8"))
    assert load_job_config(root).land_base_update is True


def test_land_base_update_can_be_turned_off(tmp_path):
    root = tmp_path / "root"
    host_config(root, land_base_update=False)
    assert load_job_config(root).land_base_update is False


@pytest.mark.parametrize("value", [0, 1, "false", None])
def test_land_base_update_must_be_a_boolean(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, land_base_update=value)
    with pytest.raises(ValueError, match="land_base_update"):
        load_job_config(root)


def test_land_conflict_fix_is_keyed_by_repository_and_off_when_omitted(tmp_path):
    root = tmp_path / "off"
    host_config(root)
    assert load_job_config(root).land_conflict_fix is None
    root = tmp_path / "on"
    host_config(root, land_conflict_fix={"github.com/sample/project": True})
    assert load_job_config(root).land_conflict_fix == {"github.com/sample/project": True}
    root = tmp_path / "bad"
    host_config(root, land_conflict_fix={"github.com/sample": True})
    with pytest.raises(ValueError, match="land_conflict_fix"):
        load_job_config(root)


def test_ci_rerun_is_keyed_by_repository_and_keeps_today_when_omitted(tmp_path):
    root = tmp_path / "off"
    host_config(root)
    assert load_job_config(root).ci_rerun is None
    root = tmp_path / "on"
    host_config(root, ci_rerun={"github.com/sample/project": "infra"})
    assert load_job_config(root).ci_rerun == {"github.com/sample/project": "infra"}


def test_short_review_is_keyed_by_repository_and_keeps_today_when_omitted(tmp_path):
    root = tmp_path / "off"
    host_config(root)
    assert load_job_config(root).short_review is None
    root = tmp_path / "on"
    host_config(root, short_review={"github.com/sample/project": True})
    assert load_job_config(root).short_review == {"github.com/sample/project": True}


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_short_review_is_a_boolean(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, short_review={"github.com/sample/project": value})
    with pytest.raises(ValueError, match="short_review"):
        load_job_config(root)


@pytest.mark.parametrize("value", [True, "all", None])
def test_ci_rerun_names_a_known_rule(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, ci_rerun={"github.com/sample/project": value})
    with pytest.raises(ValueError, match="ci_rerun"):
        load_job_config(root)


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_land_conflict_fix_must_be_a_boolean(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, land_conflict_fix={"github.com/sample/project": value})
    with pytest.raises(ValueError, match="land_conflict_fix"):
        load_job_config(root)


def test_four_and_five_reviews_are_allowed_for_the_host_and_a_job(tmp_path):
    root = tmp_path / "root"
    jobs = Jobs(root)
    for value in (4, 5):
        job = jobs.submit({**payload(tmp_path, f"job{value}"), "max_reviews": value}, value)
        assert job.max_reviews == value
    host_config(root, max_reviews=5)
    assert load_job_config(root).max_reviews == 5


def test_max_reviews_is_per_job_over_host_over_built_in_and_frozen_at_submit(tmp_path):
    root = tmp_path / "root"
    jobs = Jobs(root)
    assert jobs.submit(payload(tmp_path, "a"), 1).max_reviews == 3  # before any host config
    path = host_config(root, max_reviews=2)
    assert jobs.submit(payload(tmp_path, "b"), 2).max_reviews == 2
    assert jobs.submit({**payload(tmp_path, "c"), "max_reviews": 1}, 3).max_reviews == 1
    path.write_text(
        json.dumps({**json.loads(path.read_text(encoding="utf-8")), "max_reviews": 3}),
        encoding="utf-8",
    )
    stored = {job.receipt_key: job.max_reviews for job in Jobs(root).load().values()}
    assert stored == {"a": 3, "b": 2, "c": 1}  # a later host change leaves a stored job alone


def test_max_checks_is_the_host_default_frozen_at_submit(tmp_path):
    root = tmp_path / "root"
    jobs = Jobs(root)
    assert jobs.submit(payload(tmp_path, "a"), 1).max_checks == 8  # built-in default
    path = host_config(root, max_checks=2)
    assert jobs.submit(payload(tmp_path, "b"), 2).max_checks == 2
    path.write_text(
        json.dumps({**json.loads(path.read_text(encoding="utf-8")), "max_checks": 5}),
        encoding="utf-8",
    )
    stored = {job.receipt_key: job.max_checks for job in Jobs(root).load().values()}
    assert stored == {"a": 8, "b": 2}  # a later host change leaves a stored job alone


@pytest.mark.parametrize("value", [True, None, "2", 2.0, 0, -1])
def test_an_invalid_host_max_checks_is_a_config_error_and_blocks_submission(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, max_checks=value)
    with pytest.raises(ValueError, match="max_checks"):
        load_job_config(root)
    with pytest.raises(ValueError, match="max_checks"):
        Jobs(root).submit(payload(tmp_path), 1)


BAD_COUNTS = [True, None, "2", 2.0, 0, 6, -1, [2]]


@pytest.mark.parametrize("value", BAD_COUNTS)
def test_an_invalid_per_job_max_reviews_is_refused_before_anything_is_stored(tmp_path, value):
    jobs = Jobs(tmp_path / "root")
    with pytest.raises(ValueError, match="max_reviews"):
        jobs.submit({**payload(tmp_path), "max_reviews": value}, 1)
    assert jobs.load() == {}
    assert not any((jobs.state.dir / "jobs").glob("*"))


@pytest.mark.parametrize("value", BAD_COUNTS)
def test_an_invalid_host_max_reviews_is_a_config_error_and_blocks_submission(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, max_reviews=value)
    with pytest.raises(ValueError, match="max_reviews"):
        load_job_config(root)
    with pytest.raises(ValueError, match="max_reviews"):
        Jobs(root).submit(payload(tmp_path), 1)
    assert Jobs(root).load() == {}


def parked(tmp_path, **changes):
    jobs = Jobs(tmp_path / "root")
    job = jobs.submit(payload(tmp_path), 10)
    job = replace(job, **changes)
    jobs.save(job, 11)
    return jobs, job


def test_resume_opens_a_fresh_cycle_and_keeps_every_record(tmp_path):
    history = ({"round": 1, "seq": 1, "ok": False}, {"round": 2, "seq": 2, "ok": False})
    jobs, job = parked(
        tmp_path,
        stage="user_wait",
        wait_reason="review_exhausted",
        resume_stage="fix",
        reviews=history,
        reviews_used=3,
        recoveries=2,
        review_inflight=4,
        retry_not_before=99.0,
    )
    assert main(["--root", str(jobs.state.root), "resume", job.id, "--reason", "again"]) == 0
    current = jobs.load()[job.id]
    assert (current.stage, current.resume_stage, current.recoveries) == ("queued", "fix", 0)
    assert (current.reviews_used, current.review_cycle_start, current.review_inflight) == (0, 2, 0)
    assert current.reviews == history and current.events[-1]["type"] == "resume"
    assert current.retry_not_before == 99.0  # a resume never skips a rate-limit deadline


def test_approval_waits_keep_the_review_cycle(tmp_path):
    jobs, job = parked(
        tmp_path, stage="review", reviews_used=2, review_cycle_start=1, reviews=({"round": 1},) * 2
    )
    root = str(jobs.state.root)
    assert main(["--root", root, "wait", job.id, "--reason", "needs a gate"]) == 0
    assert main(["--root", root, "approve", job.id, "--reason", "ok"]) == 0
    current = jobs.load()[job.id]
    assert (current.stage, current.reviews_used, current.review_cycle_start) == ("queued", 2, 1)


def test_landing_defaults_history_and_frozen_state(tmp_path):
    job = Jobs(tmp_path / "root").submit(payload(tmp_path))
    assert job.land is False and dict(job.land_state) == {} and job.base_predecessor == ""
    data = job.to_json()
    for key in ("land", "land_state", "base_predecessor"):
        del data[key]
    assert decode_job(data).land is False
    saved = replace(job, land_state={"install": {"status": "disabled"}, "runs": [1]})
    with pytest.raises(TypeError):
        saved.land_state["install"]["status"] = "succeeded"
    assert saved.land_state["runs"] == (1,)
    assert saved.to_json()["land_state"] == {"install": {"status": "disabled"}, "runs": [1]}


def test_an_older_record_starts_its_check_cycle_at_the_current_check_record(tmp_path):
    job = Jobs(tmp_path / "root").submit(payload(tmp_path))
    data = job.to_json()
    data["checks"] = [{"seq": 1, "ok": True}, {"seq": 2, "ok": True}]
    for key in ("max_checks", "check_cycle_start"):
        del data[key]
    older = decode_job(data)
    # History cannot prove which run belongs to the current cycle, so it is not charged.
    assert (older.max_checks, older.check_cycle_start) == (8, 2)


@pytest.mark.parametrize("value", [0, 1, None, "true", [], {}])
def test_landing_rejects_nonboolean_submission(tmp_path, value):
    with pytest.raises(ValueError, match="land must be boolean"):
        Jobs(tmp_path / "root").submit({**payload(tmp_path), "land": value})


def test_landing_requires_building_code_and_publication(tmp_path):
    jobs = Jobs(tmp_path / "root")
    for data in (
        {**payload(tmp_path), "land": True},
        _code_payload(tmp_path, "code", land=True),
        {
            **_code_payload(tmp_path, "review", land=True),
            "review_target": {"files": ["intent.md"]},
        },
    ):
        if "review_target" in data:
            for key in ("outputs", "check_command", "checklist", "progress"):
                del data[key]
        with pytest.raises(ValueError, match="land requires"):
            jobs.submit(data)


def test_landing_accepts_caller_assertion_without_checked_marker(tmp_path):
    repo = make_repo(tmp_path, "publication")
    data = _code_payload(
        tmp_path,
        "land",
        target=str(repo),
        land=True,
        approval_scope="Approved scope assertion without special keywords",
        public_text=[{"id": "result", "base": "HEAD"}],
    )
    job = Jobs(tmp_path / "root").submit(data)
    assert job.land and job.public_text[0]["base"] == git(repo, "rev-parse", "HEAD")
    assert not job.texts and not job.land_state
    with pytest.raises(ValueError, match="unknown fields"):
        Jobs(tmp_path / "other").submit({**data, "land_state": {"S": "a" * 40}})


@pytest.mark.parametrize("key", ["approval_scope", "approval_source"])
def test_landing_requires_nonempty_approval_records(tmp_path, key):
    data = _code_payload(tmp_path, "land", land=True)
    data[key] = " "
    with pytest.raises(ValueError, match=key):
        Jobs(tmp_path / "root").submit(data)


@pytest.mark.parametrize(
    "command",
    [
        [],
        "wrapper {sha}",
        ["wrapper"],
        ["wrapper", "{sha:.8}"],
        ["wrapper", "{sha!r}"],
        ["wrapper", "{sha[0]}"],
        ["wrapper", "{other}"],
        ["wrapper", "{{sha}}"],
        ["sh", "-c", "wrapper {sha}"],
    ],
)
def test_host_install_command_rejects_unpinned_or_interpreted_templates(tmp_path, command):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["install_command"] = command
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="install_command"):
        load_job_config(root)


@pytest.mark.parametrize(
    "command",
    [
        None,
        ["wrapper", "{sha}", "{target}"],
        ["installer", "git+https://forge.invalid/owner/repo.git@{sha}"],
    ],
)
def test_host_install_command_is_optional_argv(tmp_path, command):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert load_job_config(root).install_command is None
    config["install_command"] = command
    path.write_text(json.dumps(config), encoding="utf-8")
    assert load_job_config(root).install_command == (tuple(command) if command else None)


@pytest.mark.parametrize(
    "hooks",
    [
        [],
        {"forge.invalid/owner/repo": None},
        {"forge.invalid/owner/repo": []},
        {"forge.invalid/owner/repo": ["wrapper"]},
        {"forge.invalid/owner/repo": ["sh", "-c", "install {sha}"]},
        {"forge.invalid/owner/repo": ["wrapper", "{other}"]},
        {"https://forge.invalid/owner/repo": ["wrapper", "{sha}"]},
        {"forge.invalid/owner/repo.git": ["wrapper", "{sha}"]},
        {"forge.invalid/owner/repo/extra": ["wrapper", "{sha}"]},
        {"forge.invalid/owner/..": ["wrapper", "{sha}"]},
        {
            "forge.invalid/Owner/Repo": ["wrapper", "{sha}"],
            "forge.invalid/owner/repo": ["other", "{sha}"],
        },
    ],
)
def test_repository_install_commands_reject_invalid_entries_at_load(tmp_path, hooks):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["install_commands"] = hooks
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="install_commands"):
        load_job_config(root)


def test_repository_install_commands_fold_the_whole_identity_case(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["install_commands"] = {"Forge.Invalid/Owner/Repo": ["wrapper", "{sha}"]}
    path.write_text(json.dumps(config), encoding="utf-8")
    loaded = load_job_config(root).install_commands
    assert loaded == {"forge.invalid/owner/repo": ("wrapper", "{sha}")}


@pytest.mark.parametrize(
    "setup",
    [
        [],
        {"forge.invalid/owner/repo": []},
        {"forge.invalid/owner/repo": [{"argv": []}]},
        {"forge.invalid/owner/repo": [{"cwd": "core"}]},
        {"forge.invalid/owner/repo": [{"argv": ["npm", "ci"], "cwd": "/abs"}]},
        {"forge.invalid/owner/repo": [{"argv": ["npm", "ci"], "cwd": "../out"}]},
        {"forge.invalid/owner/repo": [{"argv": ["npm", "ci"], "cwd": "."}]},
        {"forge.invalid/owner/repo": [{"argv": ["npm", "ci"], "env": {}}]},
        {"forge.invalid/owner/repo": [["npm", "ci"]]},
        {"forge.invalid/owner": [{"argv": ["npm", "ci"]}]},
        {
            "forge.invalid/Owner/Repo": [{"argv": ["a"]}],
            "forge.invalid/owner/repo": [{"argv": ["b"]}],
        },
    ],
)
def test_worktree_setup_commands_reject_invalid_entries_at_load(tmp_path, setup):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["worktree_setup_commands"] = setup
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="worktree_setup_commands"):
        load_job_config(root)


def test_worktree_setup_commands_load_steps_with_a_default_folder(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert "worktree_setup_commands" not in config
    config["worktree_setup_commands"] = {
        "Forge.Invalid/Owner/Repo": [
            {"cwd": "core", "argv": ["poetry", "install"]},
            {"argv": ["npm", "ci"]},
        ]
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    loaded = load_job_config(root).worktree_setup_commands
    assert loaded == {
        "forge.invalid/owner/repo": (
            {"cwd": "core", "argv": ("poetry", "install")},
            {"cwd": "", "argv": ("npm", "ci")},
        )
    }


def test_init_omits_the_optional_install_keys(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    written = json.loads((root / "taskwatch" / "jobs-config.json").read_text(encoding="utf-8"))
    assert "install_command" not in written
    assert "install_commands" not in written


@pytest.mark.parametrize(
    "extra,mode,command",
    [
        ({}, "rpc", None),
        ({"worker_mode": "rpc"}, "rpc", None),
        ({"worker_mode": "rpc", "worker_command": ["unused"]}, "rpc", ("unused",)),
        (
            {"worker_mode": "print", "worker_command": ["worker", "{literal}", "--flag"]},
            "print",
            ("worker", "{literal}", "--flag"),
        ),
    ],
)
def test_worker_configuration_preserves_literal_argv_and_review_defaults(
    tmp_path, extra, mode, command
):
    root = tmp_path / "root"
    host_config(root, omp_command=["unavailable-omp.invalid"], **extra)
    config = load_job_config(root)
    assert (config.worker_mode, config.worker_command) == (mode, command)
    assert config.omp_command == ("unavailable-omp.invalid",)
    assert config.review_mode == "rpc"
    assert config.review_command is None


@pytest.mark.parametrize(
    "extra",
    [
        {"worker_mode": "unknown"},
        {"worker_mode": None},
        {"worker_mode": 1},
        {"worker_mode": []},
        {"worker_mode": {}},
        {"worker_mode": "print"},
        {"worker_command": None},
        {"worker_command": []},
        {"worker_command": "worker"},
        {"worker_command": [""]},
        {"worker_command": [" "]},
        {"worker_command": ["worker", ""]},
        {"worker_command": ["worker", 1]},
    ],
)
def test_worker_configuration_rejects_invalid_modes_and_commands(tmp_path, extra):
    root = tmp_path / "root"
    path = host_config(root)
    data = {**json.loads(path.read_text(encoding="utf-8")), **extra}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="worker_(mode|command)"):
        load_job_config(root)


@pytest.mark.parametrize("command", [None, [], "", ["worker", ""], [1]])
def test_print_still_validates_unused_omp_argv(tmp_path, command):
    root = tmp_path / "root"
    path = host_config(root, worker_mode="print", worker_command=["worker"])
    data = {**json.loads(path.read_text(encoding="utf-8")), "omp_command": command}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="omp_command"):
        load_job_config(root)


@pytest.mark.parametrize(
    "roles,loaded",
    [(None, None), ([], ()), (["@strong", "@task"], ("@strong", "@task"))],
)
def test_host_worker_roles_load_and_an_absent_or_empty_list_allows_none(tmp_path, roles, loaded):
    root = tmp_path / "root"
    host_config(root, worker_roles=roles)
    assert load_job_config(root).worker_roles == loaded


@pytest.mark.parametrize(
    "roles,error",
    [
        ("@strong", "worker_roles must be a list"),
        ({"@strong": 1}, "worker_roles must be a list"),
        ([1], "worker_roles needs nonempty strings"),
        (["strong"], "worker_roles entries must match"),
        (["@Strong"], "worker_roles entries must match"),
        (["@1x"], "worker_roles entries must match"),
    ],
)
def test_host_worker_roles_reject_invalid_entries_at_load(tmp_path, roles, error):
    root = tmp_path / "root"
    host_config(root, worker_roles=roles)
    with pytest.raises(ValueError, match=error):
        load_job_config(root)


def test_init_omits_the_optional_worker_roles_key(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    written = json.loads((root / "taskwatch" / "jobs-config.json").read_text(encoding="utf-8"))
    assert "worker_roles" not in written


def test_submission_freezes_an_allowed_worker_role(tmp_path):
    root = tmp_path / "root"
    path = host_config(root, worker_roles=["@strong", "@task"])
    jobs = Jobs(root)
    job = jobs.submit(_code_payload(tmp_path, "msg:1", worker_role="@strong"), 10)
    assert job.worker_role == "@strong"
    assert jobs.load()[job.id].worker_role == "@strong"
    plain = jobs.submit(_code_payload(tmp_path, "msg:2"), 20)
    assert plain.worker_role == ""
    # A later host change does not reinterpret a job that exists.
    data = {**json.loads(path.read_text(encoding="utf-8")), "worker_roles": []}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert jobs.load()[job.id].worker_role == "@strong"


@pytest.mark.parametrize(
    "host,error",
    [
        ({}, "worker_role needs host worker_roles"),
        ({"worker_roles": ["@task"]}, "not in the host worker_roles"),
        ({"worker_roles": []}, "not in the host worker_roles"),
        (
            {
                "worker_mode": "print",
                "worker_command": ["worker.invalid"],
                "worker_roles": ["@strong"],
            },
            "worker_role needs worker_mode rpc",
        ),
    ],
)
def test_submission_refuses_a_worker_role_the_host_does_not_allow(tmp_path, host, error):
    root = tmp_path / "root"
    host_config(root, **host)
    jobs = Jobs(root)
    with pytest.raises(ValueError, match=error):
        jobs.submit(_code_payload(tmp_path, "msg:1", worker_role="@strong"))
    assert jobs.load() == {}


@pytest.mark.parametrize("role", ["strong", "@", "@Strong", "@1x", "@str ong", 1, None, ["@a"]])
def test_submission_rejects_a_worker_role_that_is_not_a_role_name(tmp_path, role):
    root = tmp_path / "root"
    host_config(root, worker_roles=["@strong"])
    with pytest.raises(ValueError, match="worker_role must match"):
        Jobs(root).submit(_code_payload(tmp_path, "msg:1", worker_role=role))


def test_submission_rejects_a_worker_role_without_a_work_stage(tmp_path):
    data = payload(tmp_path)
    for key in ("outputs", "check_command", "checklist", "progress"):
        del data[key]
    data.update(review_target={"files": ["intent.md"]}, worker_role="@strong")
    root = tmp_path / "root"
    host_config(root, worker_roles=["@strong"])
    with pytest.raises(ValueError, match="worker_role applies only to a job with a work stage"):
        Jobs(root).submit(data)


def test_submission_rejects_a_directory_output_of_the_target_only_for_a_code_job(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    jobs = Jobs(tmp_path / "root")
    with pytest.raises(ValueError, match="output is a directory.*docs"):
        jobs.submit(_code_payload(tmp_path, "dir", target=str(repo), outputs=["docs"]))
    assert jobs.load() == {}
    job = jobs.submit(_code_payload(tmp_path, "file", target=str(repo), outputs=["docs/a.md"]))
    assert job.outputs == ("docs/a.md",)
    # A source or design job writes in its own work folder, so a same-named target folder
    # does not refuse it.
    other = jobs.submit(
        {**payload(tmp_path, "src"), "target": str(repo), "outputs": ["docs"]},
    )
    assert other.outputs == ("docs",)


def _chain(tmp_path):
    """A target repository with a first job `first`, whose branch exists as mid-work."""
    repo = make_repo(tmp_path)
    jobs = Jobs(tmp_path / "root")
    first = jobs.submit(_code_payload(tmp_path, "first", target=str(repo)), 10)
    git(repo, "branch", f"taskwatch/{first.id[:8]}", "HEAD")
    return repo, jobs, first


def test_public_text_base_takes_the_receipt_reference_of_the_job_base(tmp_path):
    repo, jobs, first = _chain(tmp_path)
    second = jobs.submit(
        _code_payload(
            tmp_path,
            "second",
            target=str(repo),
            predecessors=["first"],
            base="@first",
            public_text=[{"id": "pr1", "base": "@first"}],
        ),
        20,
    )
    assert second.base_predecessor == first.id
    # Workspace creation resolves it together with the job base.
    assert second.public_text[0]["base"] == "@first"
    assert jobs.load()[second.id].public_text[0]["base"] == "@first"


@pytest.mark.parametrize("job_base", [None, "@other", "HEAD"])
def test_public_text_receipt_base_must_equal_the_job_base(tmp_path, job_base):
    repo, jobs, _ = _chain(tmp_path)
    jobs.submit(_code_payload(tmp_path, "other", target=str(repo)), 15)
    extra = {} if job_base is None else {"base": job_base}
    with pytest.raises(ValueError, match="must equal the job base"):
        jobs.submit(
            _code_payload(
                tmp_path,
                "second",
                target=str(repo),
                public_text=[{"id": "pr1", "base": "@first"}],
                **extra,
            )
        )


def test_public_text_ref_that_cannot_match_a_running_predecessor_is_rejected(tmp_path):
    repo, jobs, first = _chain(tmp_path)
    # The predecessor's branch resolves now, but its tip moves until the job ends.
    for ref in ("HEAD", f"taskwatch/{first.id[:8]}"):
        with pytest.raises(ValueError, match="same @<receipt key> as base"):
            jobs.submit(
                _code_payload(
                    tmp_path,
                    "second",
                    target=str(repo),
                    base="@first",
                    public_text=[{"id": "pr1", "base": ref}],
                ),
                20,
            )
    # A predecessor that has not started has no branch, which the pin says in the same words.
    jobs.submit(_code_payload(tmp_path, "later", target=str(repo)), 30)
    with pytest.raises(ValueError, match="give public_text base the same reference"):
        jobs.submit(
            _code_payload(
                tmp_path,
                "third",
                target=str(repo),
                base="@later",
                public_text=[{"id": "pr1", "base": "taskwatch/not-yet"}],
            ),
            40,
        )


def test_public_text_ref_still_matches_a_finished_nonlanding_predecessor(tmp_path):
    repo, jobs, first = _chain(tmp_path)
    jobs.save(replace(first, stage="deliver_pending", branch=f"taskwatch/{first.id[:8]}"), 15)
    second = jobs.submit(
        _code_payload(
            tmp_path,
            "second",
            target=str(repo),
            base="@first",
            public_text=[{"id": "pr1", "base": "HEAD"}],
        ),
        20,
    )
    assert second.public_text[0]["base"] == git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("explicit", [False, True])
def test_receipt_base_adds_its_predecessor_once(tmp_path, explicit):
    jobs = Jobs(tmp_path / "root")
    first = jobs.submit(_code_payload(tmp_path, "parent"), 10)
    second = jobs.submit(
        _code_payload(
            tmp_path,
            "child",
            base="@parent",
            predecessors=[first.id] if explicit else [],
        ),
        20,
    )
    assert jobs.load()[second.id].predecessors == (first.id,)


def test_review_bot_config_defaults_normalization_and_immutability(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert "review_bots" not in config and "review_bot_wait" not in config
    assert load_job_config(root).review_bots is None
    assert load_job_config(root).review_bot_wait == 600
    config.update(review_bots={"Forge.Invalid/Owner/Repo": ["review-app"]}, review_bot_wait=42)
    path.write_text(json.dumps(config), encoding="utf-8")
    loaded = load_job_config(root)
    assert loaded.review_bots == {"forge.invalid/owner/repo": ("review-app",)}
    assert loaded.review_bot_wait == 42
    with pytest.raises(TypeError):
        loaded.review_bots["forge.invalid/owner/repo"] = ()


@pytest.mark.parametrize(
    "value",
    [
        [],
        {"forge.invalid/owner/repo": []},
        {"forge.invalid/owner/repo": "review-app"},
        {"forge.invalid/owner/repo": ["Review-App"]},
        {"forge.invalid/owner/repo": ["bad_slug"]},
        {"forge.invalid/owner/repo": [None]},
        {"forge.invalid/owner/repo.git": ["review-app"]},
        {"https://forge.invalid/owner/repo": ["review-app"]},
        {"forge.invalid/owner/..": ["review-app"]},
        {"Forge.Invalid/Owner/Repo": ["review-app"], "forge.invalid/owner/repo": ["other"]},
    ],
)
def test_review_bot_config_rejects_invalid_mapping(tmp_path, value):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["review_bots"] = value
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="review_bots"):
        load_job_config(root)


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "600", None])
def test_review_bot_wait_rejects_nonpositive_noninteger_values(tmp_path, value):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["review_bot_wait"] = value
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="review_bot_wait"):
        load_job_config(root)


def test_check_slots_is_an_optional_positive_integer(tmp_path):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert "check_slots" not in config
    assert load_job_config(root).check_slots is None
    config["check_slots"] = 3
    path.write_text(json.dumps(config), encoding="utf-8")
    assert load_job_config(root).check_slots == 3


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "1", None, [1]])
def test_check_slots_rejects_nonpositive_noninteger_values(tmp_path, value):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["check_slots"] = value
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="check_slots"):
        load_job_config(root)


def test_heavy_commands_are_opt_in(tmp_path):
    root = tmp_path / "root"
    path = host_config(root)
    assert "heavy_commands" not in json.loads(path.read_text())
    assert load_job_config(root).heavy_commands is None
    host_config(root, check_slots=2, heavy_commands=["vitest", "pytest"])
    assert load_job_config(root).heavy_commands == ("vitest", "pytest")


def test_heavy_commands_need_check_slots(tmp_path):
    root = tmp_path / "root"
    host_config(root, heavy_commands=["pytest"])
    with pytest.raises(ValueError, match="heavy_commands requires check_slots"):
        load_job_config(root)


@pytest.mark.parametrize("value", [None, "pytest", [], [1], ["../pytest"], ["pytest -q"], ["."]])
def test_heavy_commands_reject_invalid_names(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, check_slots=2, heavy_commands=value)
    with pytest.raises(ValueError, match="heavy_commands"):
        load_job_config(root)


# --- the landing flow settings ---------------------------------------------------------------


def _land_payload(tmp_path: Path, receipt: str, **extra: object) -> dict:
    repo = make_repo(tmp_path, f"repo-{receipt}")
    git(repo, "remote", "add", "origin", "https://github.com/sample/project.git")
    return _code_payload(
        tmp_path,
        receipt,
        target=str(repo),
        land=True,
        public_text=[{"id": "pr", "base": "main"}],
        **extra,
    )


def test_landing_flow_defaults_come_from_the_repository_and_a_submission(tmp_path):
    root = tmp_path / "root"
    host_config(
        root,
        ci_before_review={"github.com/sample/project": True},
        merge_method={"github.com/sample/project": "merge"},
        ci_fix_max={"github.com/sample/project": 1},
    )
    jobs = Jobs(root)
    data = _land_payload(tmp_path, "flow")
    job = jobs.submit(data, 10)
    assert (job.ci_before_review, job.merge_method, job.ci_fix_max) == (True, "merge", 1)
    override = jobs.submit(
        {
            **data,
            "receipt_key": "flow2",
            "ci_before_review": False,
            "merge_method": "squash",
            "ci_fix_max": 0,
        },
        11,
    )
    assert (override.ci_before_review, override.merge_method, override.ci_fix_max) == (
        False,
        "squash",
        0,
    )


def test_an_omitted_landing_flow_keeps_todays_order(tmp_path):
    root = tmp_path / "root"
    host_config(root)
    job = Jobs(root).submit(_land_payload(tmp_path, "plain"), 10)
    assert (job.ci_before_review, job.merge_method, job.ci_fix_max) == (False, "squash", 2)


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("ci_before_review", "yes", "ci_before_review"),
        ("merge_method", "rebase", "merge_method"),
        ("ci_fix_max", 11, "ci_fix_max"),
        ("ci_fix_max", -1, "ci_fix_max"),
    ],
)
def test_a_landing_flow_setting_must_be_valid(tmp_path, field, value, error):
    jobs = Jobs(tmp_path / "root")
    with pytest.raises(ValueError, match=error):
        jobs.submit({**_land_payload(tmp_path, "bad"), field: value}, 10)
    assert jobs.load() == {}


def test_a_flow_setting_needs_a_landing_job(tmp_path):
    jobs = Jobs(tmp_path / "root")
    data = _code_payload(tmp_path, "plain")
    data["ci_fix_max"] = 1
    with pytest.raises(ValueError, match="landing job"):
        jobs.submit(data, 10)


@pytest.mark.parametrize(
    "key,value",
    [
        ("ci_before_review", {"github.com/sample/project": "yes"}),
        ("merge_method", {"github.com/sample/project": "rebase"}),
        ("ci_fix_max", {"github.com/sample/project": 11}),
        ("ci_fix_max", {"Sample/Project": 1}),
    ],
)
def test_the_host_flow_settings_are_validated(tmp_path, key, value):
    root = tmp_path / "root"
    host_config(root, **{key: value})
    with pytest.raises(ValueError, match=key):
        load_job_config(root)


# --- amend -----------------------------------------------------------------------------------

COUNTERS = (
    "reviews_used",
    "review_cycle_start",
    "check_cycle_start",
    "max_reviews",
    "recoveries",
)


def amendable(tmp_path, **changes):
    """A code job with work and review inputs, as the scan leaves it at a step."""
    work, review = tmp_path / "w.txt", tmp_path / "r.txt"
    work.write_text("work input", encoding="utf-8")
    review.write_text("review input", encoding="utf-8")
    jobs = Jobs(tmp_path / "root")
    data = _code_payload(tmp_path, "amend:1", inputs={"work": [str(work)], "review": [str(review)]})
    state = {
        "attempt": 1,
        "unit": "u",
        "reviews_used": 1,
        "review_cycle_start": 0,
        "check_cycle_start": 0,
        "recoveries": 2,
        **changes,
    }
    job = replace(jobs.submit(data, 10), **state)
    jobs.save(job, 11)
    return jobs, job


def new_file(tmp_path, name: str, text: str) -> str:
    path = tmp_path / "new" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def doc(tmp_path, *keys: str) -> dict:
    """A document that changes each named key."""
    make = {
        "spec": lambda: new_file(tmp_path, "spec.md", VALID_SPEC + "\nAmended.\n"),
        "intent": lambda: new_file(tmp_path, "intent.md", "Amended intent"),
        "work": lambda: {"work": [new_file(tmp_path, "w.txt", "amended work")]},
        "review": lambda: {"review": [new_file(tmp_path, "r.txt", "amended review")]},
        "prompt": lambda: "Amended prompt",
    }
    document: dict = {}
    for key in keys:
        value = make[key]()
        if key in {"work", "review"}:
            document.setdefault("inputs", {}).update(value)
        else:
            document[key] = value
    return document


@pytest.mark.parametrize(
    "stage,resume,keys,expected",
    [
        ("queued", "work", ("spec",), "queued"),
        ("approval_wait", "work", ("spec",), "approval_wait"),
        ("user_wait", "fix", ("spec",), "user_wait"),
        ("work", "work", ("spec",), "work"),
        ("fix", "fix", ("intent",), "fix"),
        ("check", "check", ("spec",), "fix"),
        ("check", "check", ("review",), "check"),
        ("review", "review", ("prompt",), "fix"),
        ("review", "review", ("review",), "check"),
        ("land", "land", ("work",), "fix"),
        ("land", "land", ("review",), "check"),
    ],
)
def test_amend_routes_each_stage_and_never_writes_the_counters(
    tmp_path, stage, resume, keys, expected
):
    jobs, job = amendable(tmp_path, stage=stage, resume_stage=resume, review_inflight=1)
    amended = jobs.amend(job.id, doc(tmp_path, *keys), "plan changed", 50.0)
    assert jobs.load()[job.id] == amended
    assert amended.stage == expected
    waiting = stage in {"queued", "approval_wait", "user_wait"}
    if waiting:
        assert (amended.resume_stage, amended.ended_at) == (job.resume_stage, job.ended_at)
    else:
        # Fenced: the closed attempt makes the runner stale, the scan stops the unit first.
        assert (amended.resume_stage, amended.ended_at) == (expected, 50.0)
        assert amended.unit == "u" and amended.attempt == 1
    assert [getattr(amended, name) for name in COUNTERS] == [
        getattr(job, name) for name in COUNTERS
    ]
    assert amended.review_inflight == (0 if stage == "review" else 1)
    event = amended.events[-1]
    assert (event["type"], event["seq"], event["reason"]) == ("amend", 1, "plan changed")
    assert (event["stage_before"], event["stage_after"]) == (stage, expected)


def test_amend_swaps_the_files_records_old_and_new_hashes_and_keeps_old_copies(tmp_path):
    jobs, job = amendable(tmp_path, stage="queued")
    amended = jobs.amend(job.id, doc(tmp_path, "spec", "work"), "new plan", 50.0)
    assert amended.spec.endswith("inputs/spec-0.a1.txt") and amended.spec != job.spec
    assert amended.inputs["work"] == (str(Path(job.spec).parent / "work-0.a1.txt"),)
    assert amended.inputs["review"] == job.inputs["review"] and amended.intent == job.intent
    # The old copies stay and keep their bytes; the manifest names exactly the current files.
    assert Path(job.spec).read_text() == VALID_SPEC
    assert Path(job.inputs["work"][0]).read_text() == "work input"
    assert amended.input_hashes.keys() == {
        amended.intent,
        amended.spec,
        *amended.inputs["work"],
        *amended.inputs["review"],
    }
    jobs.verify_inputs(amended)
    changes = amended.events[-1]["changes"]
    assert changes["spec"]["old"] == job.input_hashes[job.spec]
    assert changes["spec"]["new"] == amended.input_hashes[amended.spec]
    assert set(changes) == {"spec", "inputs.work"}


def test_a_second_amend_gets_seq_two_and_keeps_both_old_copies(tmp_path):
    jobs, job = amendable(tmp_path, stage="queued")
    first = jobs.amend(job.id, doc(tmp_path, "spec"), "one", 50.0)
    new = new_file(tmp_path, "spec2.md", VALID_SPEC + "\nSecond.\n")
    second = jobs.amend(job.id, {"spec": new}, "two", 60.0)
    assert second.events[-1]["seq"] == 2 and second.spec.endswith("spec-0.a2.txt")
    assert second.events[-1]["changes"]["spec"]["old"] == first.input_hashes[first.spec]
    assert Path(job.spec).is_file() and Path(first.spec).is_file()
    jobs.verify_inputs(second)


def test_an_interrupted_amend_leaves_copies_that_the_next_amend_skips(tmp_path):
    jobs, job = amendable(tmp_path, stage="queued")
    (Path(job.spec).parent / "spec-0.a1.txt").write_text("left by a crash", encoding="utf-8")
    amended = jobs.amend(job.id, doc(tmp_path, "spec"), "retry", 50.0)
    assert amended.events[-1]["seq"] == 2 and amended.spec.endswith("spec-0.a2.txt")
    assert (Path(job.spec).parent / "spec-0.a1.txt").read_text() == "left by a crash"


def test_amend_replaces_the_prompt_and_an_input_role_without_touching_the_other(tmp_path):
    jobs, job = amendable(tmp_path, stage="queued")
    amended = jobs.amend(job.id, doc(tmp_path, "prompt", "review"), "reword", 50.0)
    assert amended.prompt == "Amended prompt" and amended.inputs["work"] == job.inputs["work"]
    assert amended.events[-1]["changes"]["prompt"] == {
        "old": hashlib.sha256(job.prompt.encode()).hexdigest(),
        "new": hashlib.sha256(b"Amended prompt").hexdigest(),
    }
    assert Path(amended.inputs["review"][0]).read_text() == "amended review"


def test_amend_without_a_review_left_stops_and_never_extends_the_limit(tmp_path):
    jobs, job = amendable(
        tmp_path, stage="review", resume_stage="review", reviews_used=3, review_inflight=1
    )
    amended = jobs.amend(job.id, doc(tmp_path, "spec"), "late change", 50.0)
    assert (amended.stage, amended.wait_reason) == ("user_wait", "amend_review_exhausted")
    assert amended.resume_stage == "fix" and amended.ended_at == 50.0
    assert "amendment 1" in amended.error and "all 3 reviews" in amended.error
    assert (amended.reviews_used, amended.max_reviews) == (3, 3)
    assert amended.spec != job.spec  # the inputs are swapped all the same
    assert [e.get("reason") for e in amended.events if e["type"] == "user_wait"] == [
        "amend_review_exhausted"
    ]
    # A step that needs no review is not stopped.
    (tmp_path / "b").mkdir()
    jobs, job = amendable(tmp_path / "b", stage="work", resume_stage="work", reviews_used=3)
    assert jobs.amend(job.id, doc(tmp_path / "b", "spec"), "ok", 50.0).stage == "work"


@pytest.mark.parametrize(
    "key",
    [
        "approval_scope",
        "target",
        "outputs",
        "check_command",
        "land",
        "base",
        "public_text",
        "max_reviews",
        "worker_role",
    ],
)
def test_amend_refuses_a_scope_key_by_name_and_points_to_the_scope_commands(tmp_path, key):
    jobs, job = amendable(tmp_path, stage="queued")
    with pytest.raises(ValueError, match=rf"{key}.*`wait` and `approve --scope`"):
        jobs.amend(job.id, {**doc(tmp_path, "spec"), key: "x"}, "no", 50.0)
    assert jobs.load()[job.id] == job


@pytest.mark.parametrize(
    "document,error",
    [({"receipt_key": "x"}, "receipt_key"), ({}, "amend needs"), (["spec"], "amend needs")],
)
def test_amend_refuses_unknown_keys_and_empty_documents(tmp_path, document, error):
    jobs, job = amendable(tmp_path, stage="queued")
    with pytest.raises(ValueError, match=error):
        jobs.amend(job.id, document, "no", 50.0)


@pytest.mark.parametrize(
    "changes",
    [
        {"stage": "deliver_pending"},
        {"stage": "done"},
        {"stage": "cancelled"},
        {"stage": "land", "land_state": {"merge_intent": True}},
        {"stage": "land", "land_state": {"S": "a" * 40}},
        {"stage": "user_wait", "land_state": {"S": "a" * 40}},
    ],
)
def test_amend_refuses_a_job_that_is_over_or_merging(tmp_path, changes):
    jobs, job = amendable(tmp_path, **changes)
    with pytest.raises(ValueError, match="new work|merge is already recorded"):
        jobs.amend(job.id, doc(tmp_path, "spec"), "late", 50.0)
    assert jobs.load()[job.id] == job


def test_amend_runs_the_submit_validators_and_writes_nothing_on_a_refusal(tmp_path):
    jobs, job = amendable(tmp_path, stage="queued")
    folder = jobs.folder(job)
    before = sorted((folder / "inputs").iterdir())
    broken = new_file(tmp_path, "broken.md", "# Spec\n\nno headings\n")
    for document, error in [
        ({"spec": broken}, "spec-template"),
        ({"prompt": "  "}, "prompt must be nonempty"),
        ({"inputs": {"other": []}}, "work/review"),
        ({"inputs": {"work": [str(tmp_path / "missing.txt")]}}, "No such file"),
        ({"intent": str(Path(job.intent))}, "inside the job folder"),
        ({"spec": str(tmp_path)}, "Is a directory"),
    ]:
        with pytest.raises((ValueError, OSError), match=error):
            jobs.amend(job.id, document, "no", 50.0)
    assert sorted((folder / "inputs").iterdir()) == before and jobs.load()[job.id] == job


def test_amend_refuses_a_reason_that_is_blank_and_a_change_that_changes_nothing(tmp_path):
    jobs, job = amendable(tmp_path, stage="queued")
    with pytest.raises(ValueError, match="needs a reason"):
        jobs.amend(job.id, doc(tmp_path, "spec"), "  ", 50.0)
    same = new_file(tmp_path, "same.md", VALID_SPEC)
    with pytest.raises(ValueError, match="changes nothing"):
        jobs.amend(job.id, {"spec": same, "prompt": job.prompt}, "same", 50.0)
    with pytest.raises(ValueError, match="unknown job"):
        jobs.amend("0" * 32, doc(tmp_path, "spec"), "x", 50.0)


def test_amend_predecessors_only_before_the_first_launch_and_without_a_cycle(tmp_path):
    jobs = Jobs(tmp_path / "root")
    first = jobs.submit(_code_payload(tmp_path, "msg-1:1"), 10)
    second = jobs.submit(_code_payload(tmp_path, "msg-1:2", predecessors=["msg-1:1"]), 20)
    third = jobs.submit(_code_payload(tmp_path, "msg-1:3"), 30)
    changed = jobs.amend(third.id, {"predecessors": ["msg-1:1", second.id]}, "chain", 40.0)
    assert changed.predecessors == (first.id, second.id)
    assert list(changed.events[-1]["changes"]["predecessors"]["ids"]) == [first.id, second.id]
    with pytest.raises(ValueError, match="wait for itself"):
        jobs.amend(first.id, {"predecessors": [third.id]}, "loop", 50.0)
    with pytest.raises(ValueError, match="unknown predecessors"):
        jobs.amend(third.id, {"predecessors": ["nope"]}, "bad", 50.0)
    started = replace(jobs.load()[second.id], attempt=1)
    jobs.save(started, 60.0)
    with pytest.raises(ValueError, match="before the job's first launch"):
        jobs.amend(second.id, {"predecessors": []}, "late", 70.0)


def test_amend_keeps_the_base_predecessor(tmp_path):
    jobs = Jobs(tmp_path / "root")
    first = jobs.submit(_code_payload(tmp_path, "msg-1:1"), 10)
    second = jobs.submit(_code_payload(tmp_path, "msg-1:2", base="@msg-1:1"), 20)
    assert second.base_predecessor == first.id
    with pytest.raises(ValueError, match="base predecessor"):
        jobs.amend(second.id, {"predecessors": []}, "drop", 30.0)


def test_the_amend_command_prints_the_record_and_wakes_the_scan(tmp_path, capsys, no_real_wake):
    jobs, job = amendable(tmp_path, stage="queued")
    document = tmp_path / "amend.json"
    document.write_text(json.dumps(doc(tmp_path, "intent")), encoding="utf-8")
    argv = [
        "--root",
        str(jobs.state.root),
        "amend",
        job.id,
        str(document),
        "--reason",
        "scope kept",
    ]
    assert main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["events"][-1]["type"] == "amend" and printed["intent"].endswith("a1.txt")
    assert no_real_wake  # `amend` can relaunch a step, so the scan runs at once
    document.write_text(json.dumps({"target": "/elsewhere"}), encoding="utf-8")
    assert main(argv) == 1
    assert "approve --scope" in capsys.readouterr().err


def _cancel_cli(root: Path, job_id: str, *flags: str) -> int:
    return main(["--root", str(root), "cancel", job_id, "--reason", "owner call", *flags])


def _two_jobs(tmp_path: Path, **second: object):
    root = tmp_path / "root"
    assert main(["--root", str(root), "init"]) == 0
    jobs = Jobs(root)
    first = jobs.submit(payload(tmp_path, "m:1"), 10)
    return root, jobs, first, jobs.submit({**payload(tmp_path, "m:2"), **second}, 11)


def test_lineage_cancel_records_the_superseding_job(tmp_path):
    root, jobs, first, second = _two_jobs(tmp_path)
    assert _cancel_cli(root, first.id, "--superseded-by", second.id) == 0
    cancelled = jobs.load()[first.id]
    assert cancelled.stage == "cancelled"
    assert cancelled.events[-1]["superseded_by"] == second.id
    assert _cancel_cli(root, second.id) == 0
    assert "superseded_by" not in jobs.load()[second.id].events[-1]


@pytest.mark.parametrize("other", ["missing", "elsewhere", "itself"])
def test_lineage_cancel_refuses_a_replacement_that_cannot_stand_in(tmp_path, capsys, other):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root, jobs, first, second = _two_jobs(tmp_path, target=str(elsewhere))
    named = {"missing": "f" * 32, "elsewhere": second.id, "itself": first.id}[other]
    assert _cancel_cli(root, first.id, "--superseded-by", named) == 1
    assert "taskwatch:" in capsys.readouterr().err
    assert jobs.load()[first.id] == first


def test_lineage_cancel_refuses_a_cycle(tmp_path, capsys):
    root, jobs, first, second = _two_jobs(tmp_path)
    assert _cancel_cli(root, first.id, "--superseded-by", second.id) == 0
    assert _cancel_cli(root, second.id, "--superseded-by", first.id) == 1
    assert "supersede itself" in capsys.readouterr().err
    assert jobs.load()[second.id] == second


def test_lineage_cancel_takes_one_link_only(tmp_path, capsys):
    root, jobs, first, second = _two_jobs(tmp_path)
    with pytest.raises(SystemExit):
        _cancel_cli(root, first.id, "--superseded-by", second.id, "--landed-as", "a" * 40)
    assert jobs.load()[first.id] == first


def _pushed_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True)
    repo = make_repo(tmp_path, "repo")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "origin", "main")
    return repo


def test_lineage_cancel_records_a_commit_that_origin_has(tmp_path):
    repo = _pushed_repo(tmp_path)
    root, jobs, first, _ = _two_jobs(tmp_path)
    jobs.save(replace(first, target=str(repo)), 12)
    sha = git(repo, "rev-parse", "HEAD")
    assert _cancel_cli(root, first.id, "--landed-as", sha[:10]) == 0
    assert jobs.load()[first.id].events[-1]["landed_as"] == sha


@pytest.mark.parametrize("revision", ["unpushed", "unknown"])
def test_lineage_cancel_refuses_a_commit_that_origin_lacks(tmp_path, capsys, revision):
    repo = _pushed_repo(tmp_path)
    (repo / "later.txt").write_text("local only\n", encoding="utf-8")
    git(repo, "add", "later.txt")
    git(repo, "commit", "-m", "local only")
    root, jobs, first, _ = _two_jobs(tmp_path)
    first = replace(first, target=str(repo))
    jobs.save(first, 12)
    sha = git(repo, "rev-parse", "HEAD") if revision == "unpushed" else "1234567"
    assert _cancel_cli(root, first.id, "--landed-as", sha) == 1
    assert "taskwatch:" in capsys.readouterr().err
    assert jobs.load()[first.id] == first


def test_submission_freezes_a_print_job_on_an_rpc_host_and_an_rpc_job_on_a_print_host(tmp_path):
    root = tmp_path / "root"
    path = host_config(root, worker_command=["worker.invalid"])
    jobs = Jobs(root)
    printed = jobs.submit(_code_payload(tmp_path, "msg:1", worker_mode="print"), 10)
    follows = jobs.submit(_code_payload(tmp_path, "msg:2"), 20)
    assert (printed.worker_mode, follows.worker_mode) == ("print", "")
    data = {**json.loads(path.read_text(encoding="utf-8")), "worker_mode": "print"}
    path.write_text(json.dumps(data), encoding="utf-8")
    rpc = jobs.submit(_code_payload(tmp_path, "msg:3", worker_mode="rpc"), 30)
    data = {key: value for key, value in data.items() if key != "worker_command"}
    data["worker_mode"] = "rpc"
    path.write_text(json.dumps(data), encoding="utf-8")
    loaded = jobs.load()
    assert (loaded[printed.id].worker_mode, loaded[rpc.id].worker_mode) == ("print", "rpc")


def test_submission_refuses_print_without_a_host_worker_command_and_stores_nothing(tmp_path):
    root = tmp_path / "root"
    host_config(root)
    jobs = Jobs(root)
    with pytest.raises(ValueError, match="worker_mode print needs host worker_command"):
        jobs.submit(_code_payload(tmp_path, "msg:1", worker_mode="print"))
    assert jobs.load() == {}


@pytest.mark.parametrize("mode", ["fast", "", None, 1, ["print"]])
def test_submission_rejects_an_unknown_worker_mode(tmp_path, mode):
    root = tmp_path / "root"
    host_config(root, worker_command=["worker.invalid"])
    jobs = Jobs(root)
    with pytest.raises(ValueError, match="worker_mode must be one of"):
        jobs.submit(_code_payload(tmp_path, "msg:1", worker_mode=mode))
    assert jobs.load() == {}


def test_a_print_job_cannot_carry_a_worker_role_but_an_rpc_job_on_a_print_host_can(tmp_path):
    root = tmp_path / "root"
    host_config(root, worker_command=["worker.invalid"], worker_roles=["@strong"])
    jobs = Jobs(root)
    with pytest.raises(ValueError, match="worker_role needs worker_mode rpc"):
        jobs.submit(_code_payload(tmp_path, "msg:1", worker_mode="print", worker_role="@strong"))
    assert jobs.load() == {}
    host_config(
        root, worker_mode="print", worker_command=["worker.invalid"], worker_roles=["@strong"]
    )
    with pytest.raises(ValueError, match="worker_role needs worker_mode rpc"):
        jobs.submit(_code_payload(tmp_path, "msg:2", worker_role="@strong"))
    job = jobs.submit(_code_payload(tmp_path, "msg:3", worker_mode="rpc", worker_role="@strong"))
    assert (job.worker_mode, job.worker_role) == ("rpc", "@strong")


def test_submission_freezes_a_print_review_job_on_an_rpc_host(tmp_path):
    root = tmp_path / "root"
    path = host_config(root, print_review_command=["reviewer.invalid", "{review}"])
    jobs = Jobs(root)
    printed = jobs.submit(_code_payload(tmp_path, "msg:1", review_mode="print"), 10)
    follows = jobs.submit(_code_payload(tmp_path, "msg:2"), 20)
    assert (printed.review_mode, follows.review_mode) == ("print", "")
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("print_review_command")
    data.update(review_mode="print", review_command=["host.invalid"])
    path.write_text(json.dumps(data), encoding="utf-8")
    rpc = jobs.submit(_code_payload(tmp_path, "msg:3", review_mode="rpc"), 30)
    assert jobs.load()[printed.id].review_mode == "print"
    assert rpc.review_mode == "rpc"


def test_submission_refuses_print_review_without_a_host_command_and_stores_nothing(tmp_path):
    root = tmp_path / "root"
    host_config(root, review_command=["rpc-reviewer.invalid"])
    jobs = Jobs(root)
    with pytest.raises(ValueError, match="review_mode print needs host print_review_command"):
        jobs.submit(_code_payload(tmp_path, "msg:1", review_mode="print"))
    assert jobs.load() == {}


@pytest.mark.parametrize("mode", ["fast", "", None, 1, ["print"]])
def test_submission_rejects_an_unknown_review_mode(tmp_path, mode):
    root = tmp_path / "root"
    host_config(root, print_review_command=["reviewer.invalid"])
    jobs = Jobs(root)
    with pytest.raises(ValueError, match="review_mode must be one of"):
        jobs.submit(_code_payload(tmp_path, "msg:1", review_mode=mode))
    assert jobs.load() == {}


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"print_review_command": []}, "print_review_command"),
        ({"print_review_command": [""]}, "print_review_command"),
        (
            {"review_mode": "print", "review_command": ["a"], "print_review_command": ["b"]},
            "print_review_command needs a host review_mode rpc",
        ),
    ],
)
def test_the_host_print_review_command_is_validated(tmp_path, extra, message):
    root = tmp_path / "root"
    host_config(root, **extra)
    with pytest.raises(ValueError, match=message):
        load_job_config(root)


def test_cleanup_days_defaults_to_14_and_is_a_positive_integer(tmp_path):
    root = tmp_path / "root"
    host_config(root)
    assert load_job_config(root).cleanup_days == 14
    host_config(root, cleanup_days=3)
    assert load_job_config(root).cleanup_days == 3


@pytest.mark.parametrize("value", [True, None, "14", 1.5, 0, -1])
def test_an_invalid_cleanup_days_is_a_config_error(tmp_path, value):
    root = tmp_path / "root"
    host_config(root, cleanup_days=value)
    with pytest.raises(ValueError, match="cleanup_days"):
        load_job_config(root)
