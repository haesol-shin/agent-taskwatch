import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from taskwatch import job_runner
from taskwatch.fingerprint import uncommitted_changes
from taskwatch.job_env import job_environment
from taskwatch.jobs import load_job_config
from tests.git_fixture import git, make_repo
from tests.test_job_delivery import write_config
from tests.test_job_runner import GIT, GOOD_FILES, PASS, Env, work_turn

PROBE = "TW_PROBE"


def _probe(expect: str) -> tuple[str, ...]:
    code = f"import os, sys; sys.exit(0 if os.environ.get('{PROBE}') == '{expect}' else 1)"
    return (sys.executable, "-c", code)


def test_path_entries_expand_home_and_extend_the_inherited_path():
    base = {"HOME": "/h", "PATH": "/usr/bin:/bin"}
    config = {"PATH": "~/.local/bin:$HOME/.bun/bin:$PATH:/opt/x", "A": "~/$HOME"}
    env = job_environment(config, base)
    assert env["PATH"] == "/h/.local/bin:/h/.bun/bin:/usr/bin:/bin:/opt/x"
    assert env["A"] == "~/$HOME"
    assert base["PATH"] == "/usr/bin:/bin"


def test_empty_env_keeps_the_inherited_environment():
    base = {"HOME": "/h", "PATH": "/usr/bin"}
    assert job_environment({}, base) == base


def test_config_env_defaults_to_empty_and_loads_values(tmp_path: Path):
    write_config(tmp_path)
    assert load_job_config(tmp_path).env == {}
    write_config(tmp_path, env={"PATH": "~/.local/bin:$PATH"})
    assert load_job_config(tmp_path).env == {"PATH": "~/.local/bin:$PATH"}


@pytest.mark.parametrize(
    "value", [["PATH"], "PATH=x", {"PATH": 1}, {"A": None}, {"": "x"}, {"A=B": "x"}]
)
def test_config_refuses_a_bad_env(tmp_path: Path, value):
    write_config(tmp_path, env=value)
    with pytest.raises(ValueError, match="env"):
        load_job_config(tmp_path)


def test_worker_and_check_get_the_configured_environment(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.config = replace(env.config, env={PROBE: "set"})
    writer = [
        sys.executable,
        "-c",
        f"import os; open('worker.txt','w').write(os.environ.get('{PROBE}',''))",
    ]
    env.scenario([work_turn(run=[writer])])
    assert env.run("work") == 0
    assert (env.folder() / "work" / "worker.txt").read_text() == "set"
    assert env.run("check", check_command=_probe("set")) == 0
    assert env.get().stage == "review"


@pytest.mark.parametrize("stage", ["work", "fix", "review", "check", "land"])
def test_shim_path_is_only_for_agent_stages(tmp_path, monkeypatch, stage):
    env = Env(tmp_path, monkeypatch)
    shims = str(env.folder() / "shims")
    monkeypatch.setenv("PATH", "/bin")
    ctx = job_runner.Ctx(
        env.jobs, env.config, replace(env.get(), stage=stage), env.folder(), tmp_path
    )
    assert ctx.env["PATH"] == "/bin"
    config = replace(env.config, check_slots=1, heavy_commands=("vitest",))
    ctx = replace(ctx, config=config)
    if stage in {"work", "fix", "review"}:
        assert ctx.env["PATH"] == f"{shims}:/bin"
        monkeypatch.setenv("PATH", f"{shims}:/bin")
        assert ctx.env["PATH"] == f"{shims}:/bin"
    else:
        monkeypatch.setenv("PATH", f"{shims}:/bin")
        assert ctx.env["PATH"] == "/bin"


def _heavy_tool(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    tool = tools / "test-tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    return tool


def test_print_worker_gets_the_real_shim_on_path(tmp_path, monkeypatch):
    _heavy_tool(tmp_path, monkeypatch)
    env = Env(tmp_path, monkeypatch)
    env.config = replace(
        env.config,
        check_slots=1,
        heavy_commands=("test-tool",),
        worker_command=(
            sys.executable,
            "-c",
            "import shutil, sys; sys.stdin.read(); print(shutil.which('test-tool'))",
        ),
    )
    assert env.run("work", worker_mode="print") == 0
    stdout = env.folder() / "logs" / f"work-a{env.attempt}.stdout"
    assert stdout.read_text().strip() == str(env.folder() / "shims/test-tool")
    assert "Heavy test commands may wait" in (env.folder() / "WORKFLOW.md").read_text()


def test_adopted_worktree_setup_does_not_receive_the_shim_path(tmp_path, monkeypatch):
    real = _heavy_tool(tmp_path, monkeypatch)
    repo = make_repo(tmp_path)
    env = Env(tmp_path, monkeypatch, review="code", target=repo)
    worktree = env.folder() / "worktree"
    git(repo, "worktree", "add", "-b", "agent/setup", str(worktree))
    shims = env.folder() / "shims"
    shims.mkdir()
    shim = shims / real.name
    shim.write_text("#!/bin/sh\nexit 99\n")
    shim.chmod(0o700)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    env.config = replace(env.config, check_slots=1, heavy_commands=(real.name,))
    env.scenario([work_turn()])
    setup = [{"cwd": ".", "argv": ["test-tool"]}]
    assert env.run("work", workspace_state="prepared", setup_steps=setup) == 0
    assert (env.folder() / "logs/setup.done").is_file()
    assert not (env.jobs.state.dir / "check-slots").exists()


def test_check_without_the_environment_does_not_see_it(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.seed(GOOD_FILES)
    assert env.run("check", check_command=_probe("set")) == 0
    assert env.get().stage == "fix"


def _tmpdir_probe(expect: str) -> tuple[str, ...]:
    code = f"import os, sys; sys.exit(0 if os.environ.get('TMPDIR') == '{expect}' else 1)"
    return (sys.executable, "-c", code)


def test_a_step_with_a_private_tmp_uses_it_as_tmpdir(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    env = Env(tmp_path, monkeypatch)
    env.config = replace(env.config, env={"TMPDIR": str(shared)})
    env.seed(GOOD_FILES)
    assert env.run("check", check_command=_tmpdir_probe("/tmp")) == 0
    assert env.get().stage == "review"
    env.config = replace(env.config, private_tmp=False)
    env.seed(GOOD_FILES)
    assert env.run("check", check_command=_tmpdir_probe(str(shared))) == 0


def test_records_live_in_the_job_folder_and_the_clean_check_needs_no_exception(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path, "repo")
    env = Env(tmp_path, monkeypatch, review="code", target=repo)
    env.scenario([work_turn(run=[["git", "add", "-A"], [*GIT, "commit", "-m", "work"]])])
    assert env.run("work") == 0
    worktree = env.folder() / "worktree"
    env.seed({"PROGRESS.md": "done\n", "checklist.json": GOOD_FILES["checklist.json"]})
    assert (env.folder() / "PROGRESS.md").is_file()
    assert not (worktree / "PROGRESS.md").exists()
    assert uncommitted_changes(worktree) == ()
    (worktree / "stray.txt").write_text("x\n", encoding="utf-8")
    assert uncommitted_changes(worktree) == ("?? stray.txt",)


def test_worker_prompt_and_workflow_name_absolute_record_paths(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.scenario([work_turn()])
    assert env.run("work") == 0
    folder = env.folder()
    prompt = env.prompts()[0]
    assert f"Progress file: {folder / 'PROGRESS.md'}" in prompt
    assert f"Checklist file: {folder / 'checklist.json'}" in prompt
    workflow = (folder / "WORKFLOW.md").read_text(encoding="utf-8")
    assert (
        f"`{folder / 'PROGRESS.md'}`" in workflow and f"`{folder / 'checklist.json'}`" in workflow
    )


def test_workflow_tells_the_worker_to_run_changed_tests_and_the_check_command_once(
    tmp_path, monkeypatch
):
    env = Env(tmp_path, monkeypatch)
    env.scenario([work_turn()])
    assert env.run("work") == 0
    text = (env.folder() / "WORKFLOW.md").read_text(encoding="utf-8")
    working, end = text.split("## While working")[1].split("## End")
    assert "only the tests that cover what you changed" in working
    flat = " ".join(working.split())
    assert "Do not run the whole test suite or the job's check command yourself" in flat
    assert "Do not put a short timeout on a test or check run" in flat
    assert "restarts from the beginning" in flat and "`timeout: 0`" in flat
    assert "check command runs once for the committed result, through the End" in flat
    assert "`--run-command` and no timeout" in flat
    assert "--run-command" in end


def test_work_and_fix_messages_run_only_changed_tests(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.scenario([work_turn()])
    assert env.run("work") == 0
    env.seed({**GOOD_FILES, "out.txt": "bad\n"})
    assert env.run("check") == 0
    assert env.get().stage == "fix"
    env.scenario([work_turn()])
    assert env.run("fix") == 0
    work, fix = env.prompts()
    for message in (work, fix):
        flat = " ".join(message.split())
        assert "run only the tests that cover what you changed" in flat
        assert "Do not run the whole test suite or the job's check command yourself" in flat
        assert "Do not put a short timeout on a test or check run" in flat
        assert "restarts from the beginning" in flat and "`timeout: 0`" in flat
        assert "The check command runs once for the committed result, through the End" in flat
        assert "`check <job> --run-command` with no timeout" in flat
        assert "Do not run the check command a second time." in flat


@pytest.mark.parametrize(("language", "name"), [("ko", "Korean"), ("en", "English"), (None, None)])
def test_the_configured_language_reaches_the_worker_and_the_reviewer(
    tmp_path, monkeypatch, language, name
):
    env = Env(tmp_path, monkeypatch)
    env.config = replace(env.config, language=language)
    env.scenario([work_turn(), {"reply": PASS}])
    assert env.run("work") == 0
    workflow = (env.folder() / "WORKFLOW.md").read_text(encoding="utf-8")
    card = f"`Card` section in {name}"
    note = f"`summary` of each finding and the items of `not_checked` in {name}"
    assert env.run("check") == 0
    assert env.run("review") == 0
    review = env.prompts()[-1]
    assert "reviewer" in review
    if name is None:
        assert "`Card` section in" not in workflow
        assert "items of `not_checked` in" not in review
    else:
        assert card in workflow and note in review


def test_old_record_naming_taskwatch_paths_still_loads_and_resolves_in_the_folder(
    tmp_path, monkeypatch
):
    env = Env(tmp_path, monkeypatch)
    env.seed({})
    old = replace(
        env.get(), checklist=".taskwatch/checklist.json", progress=".taskwatch/progress.md"
    )
    with env.jobs.state.lock():
        env.jobs.save(old, 1500.0)
    loaded = env.get()
    assert (loaded.checklist, loaded.progress) == (
        ".taskwatch/checklist.json",
        ".taskwatch/progress.md",
    )
    records = env.folder() / ".taskwatch"
    records.mkdir()
    (records / "progress.md").write_text("done\n", encoding="utf-8")
    (records / "checklist.json").write_text(GOOD_FILES["checklist.json"], encoding="utf-8")
    env.seed({"out.txt": "ok\n", "brief.md": GOOD_FILES["brief.md"]})
    assert env.run("check") == 0
    assert env.get().checks[-1]["problems"] == ()
