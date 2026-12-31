"""The reviewer launcher builds the omp command from an agent file and the guideline folder."""

import ctypes
import json
import os
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from taskwatch import reviewer_launch
from taskwatch.job_runner import _guidelines
from taskwatch.review_docs import docs_dir, profile_names
from taskwatch.reviewer_launch import (
    LaunchError,
    _guideline_files,
    main,
    parse_agent,
    plan,
    system_prompt,
)

AGENT = """---
name: reviewer
description: "Read-only review"
tools: read, find, grep, bash
spawns: scout
model: "@slow"
thinking-level: high
autoloadSkills: [review-core]
output:
  properties:
    overall_correctness:
      enum: [correct, incorrect]
---

Find every problem. Read-only.
"""

FAKE_OMP = f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert args[:2] == ["agents", "unpack"], args
target = Path(args[args.index("--dir") + 1])
for name in ("task", "scout", "reviewer", "sonic"):
    (target / f"{{name}}.md").write_text(f"---\\nname: {{name}}\\ndescription: d\\n---\\nbody\\n")
print(json.dumps({{"total": 4}}))
"""


@pytest.fixture
def omp(tmp_path, monkeypatch) -> str:
    path = tmp_path / "bin" / "fake-omp"
    path.parent.mkdir()
    path.write_text(FAKE_OMP, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "agent-dir"))
    monkeypatch.chdir(tmp_path)
    return str(path)


@pytest.fixture
def guidelines(tmp_path) -> Path:
    folder = tmp_path / "guidelines"
    folder.mkdir()
    for name in (*profile_names("code"), "design.md", "source.md"):
        (folder / name).write_text(f"rule text of {name}\n", encoding="utf-8")
    return folder


def agent_file(tmp_path: Path, text: str = AGENT) -> Path:
    path = tmp_path / "reviewer.md"
    path.write_text(text, encoding="utf-8")
    return path


def command(capsys, *args: str) -> list[str]:
    assert main([*args, "--print-command"]) == 0
    return shlex.split(capsys.readouterr().out)


# --- agent definition -----------------------------------------------------------------------


def test_front_matter_gives_tools_spawns_model_and_body():
    agent = parse_agent(AGENT)
    assert agent.tools == ("read", "find", "grep", "bash")
    assert (agent.spawns, agent.models, agent.thinking) == (("scout",), ("@slow",), "high")
    assert agent.body == "Find every problem. Read-only.\n"


@pytest.mark.parametrize(
    "text, spawns",
    [("spawns: '*'\n", None), ("spawns: [scout, spec]\n", ("scout", "spec")), ("", ())],
)
def test_spawns_forms(text, spawns):
    assert parse_agent(f"---\nname: r\ntools: []\n{text}---\nbody\n").spawns == spawns


@pytest.mark.parametrize(
    "text", ["no front matter\n", "---\nname: r\nbody\n", "---\ntools: read\n---\nx\n"]
)
def test_a_definition_without_usable_front_matter_is_refused(text):
    with pytest.raises(LaunchError):
        parse_agent(text)


# --- the command ----------------------------------------------------------------------------


def built(tmp_path, agent_text=AGENT, layer=None):
    agent = parse_agent(agent_text)
    files = [("common.md", "common text\n"), ("code.md", "code text\n")]
    return plan(agent, files, layer, "omp", tmp_path / "work")


def test_prompt_is_body_then_each_guideline_in_full_then_the_layer():
    agent = parse_agent(AGENT)
    text = system_prompt(agent, [("common.md", "one\n"), ("code.md", "two\n")], "layer\n")
    assert text.index("Find every problem") < text.index("one") < text.index("two")
    assert text.index("two") < text.index("layer")
    assert '<guideline file="common.md">\none\n</guideline>' in text
    assert "review-core" not in text


def test_editing_a_guideline_changes_the_next_command_and_files(tmp_path):
    first = plan(parse_agent(AGENT), [("c.md", "v1\n")], None, "omp", tmp_path)
    again = plan(parse_agent(AGENT), [("c.md", "v1\n")], None, "omp", tmp_path)
    second = plan(parse_agent(AGENT), [("c.md", "v2\n")], None, "omp", tmp_path)
    assert first.argv == again.argv
    assert first.system_path != second.system_path
    reviewer_launch.materialize(second)
    assert "v2" in second.system_path.read_text(encoding="utf-8")


# --- the program ----------------------------------------------------------------------------


def launch_fixture(tmp_path, guidelines, source, agent_text=AGENT):
    peer = tmp_path / "fake-omp"
    peer.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    peer.chmod(0o700)
    env = dict(
        os.environ,
        HOME=str(tmp_path / "home"),
        TMPDIR=str(tmp_path),
        PI_CODING_AGENT_DIR=str(tmp_path / "config"),
        PYTHONPATH=str(Path(reviewer_launch.__file__).resolve().parent.parent),
    )
    argv = [
        sys.executable,
        "-m",
        "taskwatch.reviewer_launch",
        "--agent",
        str(agent_file(tmp_path, agent_text)),
        "--guidelines",
        str(guidelines),
        "--omp",
        str(peer),
        "--work-dir",
        str(tmp_path / "work"),
    ]
    return argv, env


def test_supervision_preserves_binary_stdout_and_drains_large_stderr(tmp_path, guidelines):
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, sys\n"
        "for _ in range(256):\n"
        "    os.write(2, b'e' * 16384)\n"
        "    os.write(1, bytes(range(256)) * 64)\n"
        "sys.exit(0)\n",
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=15)
    assert result.returncode == 0
    assert result.stdout == bytes(range(256)) * (64 * 256)
    assert result.stderr == b"e" * (16384 * 256)


@pytest.mark.parametrize("tool", ["ast_grep", "unknown_review_tool", "task"])
def test_required_tool_rejection_names_agent_effective_tools_and_original_diagnostic(
    tmp_path, guidelines, tool
):
    diagnostic = f"Unknown tool: {tool}. Valid tools: read, grep"
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        f"import sys\nsys.stderr.write({diagnostic!r} + '\\n')\nsys.exit(23)\n",
        AGENT.replace("tools: read, find, grep, bash", f"tools: read, {tool}"),
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=10)
    assert result.returncode == 23 and result.stdout == b""
    error = result.stderr.decode()
    assert diagnostic in error
    assert f"--agent {tmp_path / 'reviewer.md'}" in error
    assert f"effective required tools: read,{tool}" in error
    assert "task" in error.split("effective required tools:", 1)[1].split(".", 1)[0]
    assert "Enable the named tool" in error and "agent definition" in error


def test_streams_are_visible_before_peer_exit_and_stdin_remains_connected(tmp_path, guidelines):
    frame = b'{"type":"ready"}\r\n'
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, sys\n"
        f"os.write(1, {frame!r})\n"
        "os.write(2, b'startup is running\\n')\n"
        "assert sys.stdin.buffer.readline() == b'continue\\n'\n",
    )
    proc = subprocess.Popen(
        argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        chunks = {"stdout": b"", "stderr": b""}
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
            selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
            deadline = time.monotonic() + 10
            while selector.get_map():
                remaining = deadline - time.monotonic()
                assert remaining > 0, "output was held until peer exit"
                for key, _ in selector.select(remaining):
                    chunks[key.data] += os.read(key.fd, 4096)
                    selector.unregister(key.fileobj)
        assert proc.poll() is None
        assert chunks == {"stdout": frame, "stderr": b"startup is running\n"}
        proc.communicate(b"continue\n", timeout=10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=10)


def test_tool_context_is_bounded_and_survives_large_shutdown_stderr(tmp_path, guidelines):
    diagnostic = b"Unknown tool: ast_grep. Valid tools: read, task\n"
    padding_size = 2 * 1024 * 1024
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, sys\n"
        f"os.write(2, {diagnostic!r})\n"
        f"for _ in range({padding_size // 16384}): os.write(2, b'x' * 16384)\n"
        "sys.exit(23)\n",
        AGENT.replace("tools: read, find, grep, bash", "tools: read, ast_grep"),
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=15)
    original = diagnostic + b"x" * padding_size
    assert result.returncode == 23 and result.stderr.startswith(original)
    context = result.stderr[len(original) :]
    assert diagnostic in context
    assert b"effective required tools: read,ast_grep,task" in context
    assert len(context) < 12 * 1024
    assert diagnostic in result.stderr[-16 * 1024 :]


def test_non_tool_failure_is_not_reclassified_or_annotated(tmp_path, guidelines):
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, sys\nos.write(2, b'configuration is unreadable\\n')\nsys.exit(37)\n",
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=10)
    assert result.returncode == 37
    assert result.stderr == b"configuration is unreadable\n"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL])
def test_child_signal_remains_signal_termination(tmp_path, guidelines, signum):
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        f"import os\nos.kill(os.getpid(), {signum})\n",
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=10)
    assert result.returncode == -signum


def wait_for_file(path, proc):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        if path.exists():
            return
        assert proc.poll() is None, "launcher exited before the peer was ready"
        time.sleep(0.01)
    pytest.fail("synthetic peer did not become ready")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_cancellation_stops_and_reaps_signal_ignoring_descendants(tmp_path, guidelines, signum):
    ready = tmp_path / "ready"
    forwarded = tmp_path / "forwarded"
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, signal, time\nfrom pathlib import Path\n"
        f"forwarded = Path({str(forwarded)!r})\n"
        "def received(signum, frame):\n"
        "    forwarded.write_text(str(signum))\n"
        "signal.signal(signal.SIGTERM, received)\n"
        "signal.signal(signal.SIGINT, received)\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    while True: time.sleep(1)\n"
        f"pending = Path({str(ready.with_suffix('.tmp'))!r})\n"
        "pending.write_text(f'{os.getpid()} {child}')\n"
        f"pending.replace({str(ready)!r})\n"
        "while True: time.sleep(1)\n",
    )
    proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        wait_for_file(ready, proc)
        pids = [int(pid) for pid in ready.read_text().split()]
        proc.send_signal(signum)
        proc.communicate(timeout=10)
        assert proc.returncode == -signum
        assert int(forwarded.read_text()) == signum
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=10)


def test_a_runtime_tool_error_is_not_a_startup_rejection(tmp_path, guidelines):
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, sys\n"
        "os.write(2, b'read tool: file not found\\nInvalid tool call arguments\\n')\n"
        "sys.exit(3)\n",
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=10)
    assert result.returncode == 3
    assert result.stderr == b"read tool: file not found\nInvalid tool call arguments\n"


@pytest.fixture
def child_subreaper():
    """Give orphaned synthetic peers a deterministic reaper instead of relying on PID 1."""
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
    assert libc.prctl(36, 1, 0, 0, 0) == 0
    try:
        yield
    finally:
        assert libc.prctl(36, previous.value, 0, 0, 0) == 0


def detached_peer(pid_file, after):
    """Two detached generations that keep both output pipes open and ignore SIGTERM."""
    return (
        "import os, signal, time\nfrom pathlib import Path\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    read_fd, write_fd = os.pipe()\n"
        "    grandchild = os.fork()\n"
        "    if grandchild == 0:\n"
        "        os.setsid()\n"
        "        os.close(read_fd)\n"
        "        os.write(write_fd, str(os.getpid()).encode())\n"
        "        os.close(write_fd)\n"
        "        while True: time.sleep(1)\n"
        "    os.close(write_fd)\n"
        "    grandchild_pid = os.read(read_fd, 40).decode()\n"
        "    os.close(read_fd)\n"
        f"    pending = Path({str(pid_file.with_suffix('.tmp'))!r})\n"
        "    pending.write_text(f'{os.getpid()} {grandchild_pid}')\n"
        f"    pending.replace({str(pid_file)!r})\n"
        "    while True: time.sleep(1)\n"
        f"while not Path({str(pid_file)!r}).exists(): time.sleep(0.01)\n" + after
    )


def cleanup_detached(pid_file):
    """Failure cleanup only: success assertions must precede this fallback."""
    if not pid_file.exists():
        return
    for pid in map(int, pid_file.read_text().split()):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass


@pytest.mark.parametrize("mode", ["exit", "rpc_exit", "rpc_timeout"])
def test_detached_descendants_are_reaped_without_holding_output_pipes(
    tmp_path, guidelines, child_subreaper, mode
):
    pid_file = tmp_path / "escaped"
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        detached_peer(
            pid_file,
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n"
            if mode == "rpc_timeout"
            else "os._exit(5)\n",
        ),
    )
    if mode != "exit":
        # An outer subprocess deadline catches close() blocking on a reader's stdout lock.
        # The actual RPC reader still receives the launcher's inherited stdout pipe.
        # The short ready limit starts only once the peer has published its pids.
        after_publication = (
            "import time\n"
            "wait = RpcClient._wait\n"
            "def wait_for_peer(*args, **kwargs):\n"
            f"    while not Path({str(pid_file)!r}).exists():\n"
            "        time.sleep(0.01)\n"
            "    return wait(*args, **kwargs)\n"
            "RpcClient._wait = wait_for_peer\n"
        )
        driver = (
            "import json, sys\nfrom pathlib import Path\n"
            "from taskwatch.job_rpc import RpcClient, RpcError\n"
            + (after_publication if mode == "rpc_timeout" else "")
            + f"rpc = RpcClient(json.loads(sys.argv[1]), Path.cwd(), "
            f"stderr_path=Path({str(tmp_path / 'rpc.stderr')!r}))\n"
            "try:\n"
            f"    rpc.start({0.5 if mode == 'rpc_timeout' else 60})\n"
            "except RpcError as exc:\n"
            "    print(type(exc).__name__ + ': ' + str(exc), flush=True)\n"
            "else:\n"
            "    raise AssertionError('unexpected ready')\n"
            "finally:\n"
            "    rpc.close(kill=True)\n"
        )
        argv = [sys.executable, "-c", driver, json.dumps(argv)]
    try:
        result = subprocess.run(argv, env=env, capture_output=True, timeout=60)
        assert result.returncode == (5 if mode == "exit" else 0)
        if mode == "rpc_exit":
            assert b"code 5" in result.stdout
        elif mode == "rpc_timeout":
            assert b"RpcTimeout:" in result.stdout
        # Timed from publication, so a slow peer start does not count against the cleanup.
        assert time.time() - pid_file.stat().st_mtime < 7
        pids = [int(pid) for pid in pid_file.read_text().split()]
        assert len(pids) == 2
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        cleanup_detached(pid_file)


def test_killing_the_launcher_does_not_leave_omp_running(tmp_path, guidelines, child_subreaper):
    ready = tmp_path / "ready"
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, time\nfrom pathlib import Path\n"
        f"pending = Path({str(ready.with_suffix('.tmp'))!r})\n"
        "pending.write_text(str(os.getpid()))\n"
        f"pending.replace({str(ready)!r})\n"
        "time.sleep(60)\n",
    )
    proc = subprocess.Popen(argv, env=env)
    pid = None
    try:
        wait_for_file(ready, proc)
        pid = int(ready.read_text())
        proc.kill()
        proc.wait(timeout=10)
        # The test is the next subreaper. Reap its adopted peer and check the real
        # termination signal, rather than calling a zombie "still running".
        until = time.monotonic() + 5
        while time.monotonic() < until:
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited == pid:
                pid = None
                assert os.waitstatus_to_exitcode(status) == -signal.SIGKILL
                break
            time.sleep(0.05)
        else:
            pytest.fail("omp outlived the launcher")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if pid is not None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def test_normal_exit_also_stops_and_reaps_leftover_descendants(tmp_path, guidelines):
    pid_file = tmp_path / "descendant"
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        "import os, time\nfrom pathlib import Path\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    while True: time.sleep(1)\n"
        f"Path({str(pid_file)!r}).write_text(str(child))\n"
        "os._exit(19)\n",
    )
    result = subprocess.run(argv, env=env, capture_output=True, timeout=10)
    assert result.returncode == 19
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_print_command_does_not_launch_peer(tmp_path, guidelines):
    marker = tmp_path / "launched"
    argv, env = launch_fixture(
        tmp_path,
        guidelines,
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('launched')\n",
    )
    result = subprocess.run([*argv, "--print-command"], env=env, capture_output=True, timeout=10)
    assert result.returncode == 0 and result.stderr == b""
    assert shlex.split(result.stdout.decode())[0] == str(tmp_path / "fake-omp")
    assert not marker.exists()


@pytest.mark.parametrize(
    "extra, message",
    [
        (["--review", "poetry"], "unknown review"),
        (["--guidelines", "{tmp}/nowhere"], "unreadable"),
        (["--agent", "{tmp}/missing.md"], "unreadable"),
    ],
)
def test_bad_input_stops_before_omp_runs(
    tmp_path, guidelines, omp, capsys, monkeypatch, extra, message
):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("omp must not start"))
    args = ["--agent", str(agent_file(tmp_path)), "--guidelines", str(guidelines), "--omp", omp]
    args += [part.replace("{tmp}", str(tmp_path)) for part in extra]
    assert main(args) == 1
    assert message in capsys.readouterr().err


def test_the_shipped_guidelines_and_launch_layers_load_for_every_review():
    folder = docs_dir("review")
    for review in ("code", "design", "source"):
        names = [name for name, _ in _guideline_files(folder, [review])]
        assert names == list(profile_names(review))
    assert [n for n, _ in _guideline_files(folder, [])][-3:] == [
        "code.md",
        "design.md",
        "source.md",
    ]
    for layer in ("taskwatch.md", "omp-alone.md"):
        assert (docs_dir("launch") / layer).read_text(encoding="utf-8").strip()


def test_the_job_copy_and_the_source_folder_give_the_same_guideline_text(tmp_path):
    copy = tmp_path / "job"
    copy.mkdir()
    _guidelines(SimpleNamespace(review="code", outputs=()), copy)  # type: ignore[arg-type]
    source = _guideline_files(docs_dir("review"), ["code"])
    assert _guideline_files(copy / "review-docs" / "agent-taskwatch" / "review", ["code"]) == source


BLOCK_AGENT = """---
name: reviewer
tools:
  - read
  - grep
spawns:
- scout
model:
  - "@slow"
---
body
"""


def test_block_lists_from_omp_unpack_are_read():
    agent = parse_agent(BLOCK_AGENT)
    assert (agent.tools, agent.spawns, agent.models) == (("read", "grep"), ("scout",), ("@slow",))


@pytest.mark.parametrize(
    "text", ["tools:\nspawns: scout\n", "tools: |\n  read\n", "tools: read\nmodel:\n"]
)
def test_a_list_the_launcher_cannot_read_is_refused_not_dropped(text):
    with pytest.raises(LaunchError, match="no value"):
        parse_agent(f"---\nname: r\n{text}---\nbody\n")


def test_missing_tools_is_refused_and_empty_tools_means_no_tools(tmp_path):
    with pytest.raises(LaunchError, match="must list its tools"):
        parse_agent("---\nname: r\n---\nbody\n")
    none = built(tmp_path, "---\nname: r\ntools: []\nspawns: []\n---\nbody\n")
    assert "--no-tools" in none.argv and "--tools" not in none.argv
    spawning = built(tmp_path, "---\nname: r\ntools: []\nspawns: scout\n---\nbody\n")
    assert spawning.argv[list(spawning.argv).index("--tools") + 1] == "task"


def test_command_carries_tools_model_prompt_overlay_and_the_only_extension(tmp_path):
    built_plan = built(tmp_path)
    argv = list(built_plan.argv)
    assert argv[argv.index("--model") + 1] == "@slow"
    assert argv[argv.index("--thinking") + 1] == "high"
    # Spawning needs the task tool even when the definition does not list it.
    assert argv[argv.index("--tools") + 1] == "read,find,grep,bash,task"
    assert argv[argv.index("--trusted-extension") + 1] == str(built_plan.extension_path)
    assert argv[argv.index("--append-system-prompt") + 1] == str(built_plan.system_path)
    assert argv[-2:] == ["--config", str(built_plan.overlay_path)]
    assert built_plan.overlay == "async:\n  enabled: false\n"
    assert "--no-extensions" not in argv and built_plan.extension_path.is_absolute()


def test_extension_holds_the_tool_and_spawn_lists(tmp_path):
    text = built(tmp_path).extension
    assert '["bash", "find", "grep", "read", "task"]' in text
    assert 'const AGENTS = ["scout"];' in text
    wildcard = built(tmp_path, AGENT.replace("spawns: scout", "spawns: '*'")).extension
    assert "const AGENTS = null;" in wildcard
    none = built(tmp_path, AGENT.replace("spawns: scout\n", "")).extension
    assert "const AGENTS = [];" in none and '"task"' not in none.split("const AGENTS")[0]


BUN = shutil.which("bun") or str(Path.home() / ".bun" / "bin" / "bun")


@pytest.mark.skipif(not Path(BUN).exists(), reason="bun is not installed")
def test_generated_extension_blocks_what_the_lists_do_not_allow(tmp_path):
    ext = built(tmp_path).extension
    path = tmp_path / "enforce.mjs"
    path.write_text(ext, encoding="utf-8")
    probe = tmp_path / "probe.mjs"
    probe.write_text(
        f"""import ext from {json.dumps(str(path))};
const on = {{}};
ext({{ on: (name, fn) => {{ on[name] = fn; }} }});
const main = {{ agent: {{ kind: "main" }} }};
const sub = {{ agent: {{ kind: "sub" }} }};
console.log(JSON.stringify([
  await on.tool_call({{ toolName: "read" }}, main),
  (await on.tool_call({{ toolName: "write" }}, main)).block,
  (await on.tool_call({{ toolName: "mcp_x" }}, main)).block,
  await on.tool_call({{ toolName: "write" }}, sub),
  await on.before_subagent_spawn({{ agent: "scout" }}),
  (await on.before_subagent_spawn({{ agent: "task" }})).block,
]));
""",
        encoding="utf-8",
    )
    out = subprocess.run([BUN, str(probe)], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [None, True, True, None, None, True]


@pytest.mark.parametrize(
    "extra", [["--config", "x.yml"], ["--tools=edit"], ["--no-tools"], ["-e", "ext.ts"]]
)
def test_options_that_would_widen_the_review_are_refused(
    tmp_path, guidelines, omp, capsys, monkeypatch, extra
):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("omp must not start"))
    args = ["--agent", str(agent_file(tmp_path)), "--guidelines", str(guidelines), "--omp", omp]
    assert main([*args, "--work-dir", str(tmp_path / "w"), *extra]) == 1
    assert "would widen" in capsys.readouterr().err
