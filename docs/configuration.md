# Configuration and state

The `taskwatch` command never imports Hermes. `--root <root>` selects the root explicitly; otherwise `HERMES_HOME`, then `~/.hermes`, is used. Select the shared root, not a worker profile root. All state lives under `<root>/taskwatch/`; records share the lock `<root>/taskwatch/state/lock`. Use persistent, nonsynchronized storage for operational state. Temporary directories are suitable only for synthetic tests.

## Job config

`taskwatch --root <root> init` writes `taskwatch/jobs-config.json` if absent:

```json
{
  "version": 1,
  "slots": 2,
  "stall_seconds": 1800,
  "omp_command": ["omp"],
  "rpc_timeout": 3600,
  "deliver_command": ["false", "{message}"],
  "max_reviews": 3,
  "max_checks": 8
}
```

All keys shown above except `max_reviews` and `max_checks` are required. The three numeric settings are positive integer counts or seconds. `omp_command` is an argument list prefix. Checks use the submission's `check_command`, not this model command. `deliver_command` is described in [Delivery](#delivery). The draft value `["false", "{message}"]` is intentionally disabled: it can never send, so edit it before use.

The optional host key `cleanup_days`, a positive integer (default 14; the `init` draft omits it), sets how many days after a job ends the scan removes its build folders and code copies; see [Code job work folders](#code-job-work-folders).

`max_reviews` limits the reviews of one cycle; see [Review limit](#review-limit). `max_checks` limits the check steps of one cycle; see [Check budget](#check-budget).

`land_command_timeout` is optional and defaults to 300 seconds. Every `git` and `gh` command the [landing](#automatic-landing) step starts uses it, and a command that outlives it stops as `land_interrupted` with the shell-joined command in the message, so the record names what hung. A timeout is not retried, because a push or pull request write may have reached GitHub and the resume reconciles the saved operation instead. A call with its own limit keeps it, such as the install hook's 300 seconds or the check step's `rpc_timeout`.

`check_slots` is optional and absent by default. When it is a positive integer, at most that many check commands run at once across every job of the host, the agent's [`check --run-command`](commands.md#check) and the [base update](#base-update) check included. A command waits for a free slot before it starts, so the wait is outside `rpc_timeout`. Each slot is an `fcntl` lock on a file under `taskwatch/state/check-slots/`; the operating system releases the lock when the holding process dies, so a killed or timed-out holder never keeps a slot. While an open attempt waits, it refreshes the job evidence every third of `stall_seconds`, so a queue longer than the stall limit is not a stall and spends no recovery; the wait checks the job again while it holds the lock, so a cancelled or replaced job releases the slot without running its check. Without the key every check command starts at once, as before. The `init` draft omits this optional key.

The same pool also admits [heavy commands](#heavy-commands) when that feature is enabled.

`install_command` is optional and defaults to `null`; optional `install_commands` selects hooks by repository identity instead. [Host install command](#host-install-command) owns their host-only argv contract, selection, frozen identity and explicit retry rules.

`land_base_update` is optional and defaults to `true`; [Base update](#base-update) owns when landing updates a moved default branch.

`ci_before_review`, `merge_method` and `ci_fix_max` are optional and keyed by repository identity (`host/owner/name`, the same canonical spelling as install hooks and review bots). `ci_before_review` publishes a draft pull request and waits for its CI before the independent review; omitting the setting keeps the previous order, review before publication. `merge_method` is `"squash"` (default) or `"merge"`; `merge` publishes the accepted result itself as the pull request head, so the merge commit keeps the worker's commits, and a moved base parks as `land_base_moved` instead of being rewritten. `ci_fix_max` bounds the fix rounds that a failing CI may spend, from 0 to 10, default 2, and is separate from `max_reviews`. A submission may set `ci_before_review`, `merge_method` and `ci_fix_max` itself; the resolved values are frozen at submit and `init` omits all three. [Automatic landing](#automatic-landing) owns the order and the return to fix.

The optional host key `short_review` is an object from repository identity (`host/owner/name`, the same canonical spelling as `ci_before_review`) to `true` or `false`; omitting it keeps a full review for every first round, and the `init` draft omits it. With `true`, round 1 of a code job that builds commits is a short review when taskwatch's diff rule says the change cannot alter behavior; the rule, the message and the later rounds are in [Short review](checks.md#short-review). The check, the CI wait and the landing do not change.

Optionally add `"review_command": ["executor", "--role", "reviewer"]` to run independent reviews with a different command prefix. Like `omp_command`, it must be a nonempty list of nonempty strings. When omitted, RPC reviews use `omp_command`. With the default `review_mode` (`"rpc"`), review commands receive `--mode rpc --no-ui`. The `init` draft omits this optional key. Work and fix select their command through [Worker execution](#worker-execution).

In `review_command` (and only there), an argument that is exactly `{guidelines}` becomes the review folder of the job's own copy of the shipped documents, and exactly `{review}` becomes the job's `review` value. The copy keeps the installed shape and holds the shipped documents the guides link, so a relative link such as `../checks.md` resolves inside the job folder; a copy with a link that names no file stops the job before a review starts and returns that review's reservation. That lets the review command be the [reviewer launcher](review-launch.md), which reads the agent definition and those guidelines when the review starts:

```json
"review_command": ["python3", "-P", "-m", "taskwatch.reviewer_launch", "--agent", "/srv/example/reviewer.md",
                   "--guidelines", "{guidelines}", "--review", "{review}"]
```

### Heavy commands

Set `"heavy_commands": ["vitest", "playwright", "pytest"]` to share the host's `check_slots` with commands launched by workers and reviewers. The list must be nonempty and contain bare executable names, not paths or arguments, and `check_slots` must be set. Omitting the list leaves PATH and checks unchanged. A host with `check_slots: 2` shares two slots between checks and heavy commands; waiting for the model does not take one.

In work, fix and review (RPC or print), taskwatch prepends a per-job shim directory to PATH. It wraps listed executables and recognizes `npx`, `npm exec`, `npm test`/`npm t`, `npm run <script>`, and `poetry run` (including `poetry run python -m pytest`). npm scripts are matched by command name in the nearest `package.json`; a leading `--prefix` or `-C` selects the lookup directory. Help, version and unrelated commands pass through. Setup, scheduled checks and landing do not get this PATH. Absolute or relative executable paths, `python -m pytest` directly, `uv run pytest`, and environments that put another executable ahead of the shim can bypass it.

A heavy run waits for a free slot and for `load1` to fall below the logical CPU count. An unavailable load reading does not block admission. The one-minute load average can lag by a minute or two after a run, leaving a free slot idle. After 30 minutes only the load gate expires; ordinary commands keep waiting for a slot. Queued and running commands refresh attempt evidence, and a replaced attempt cannot keep waiting or running its direct child. This does not extend the RPC idle limit: a single tool call that emits no progress frames can still time out under `rpc_timeout`.

The slot is held until the command exits. Wrapped commands and checks in a slot set `TASKWATCH_SLOT_HELD=1` and cap Vitest via `VITEST_MAX_WORKERS` at two. A wrapped Playwright invocation lowers explicit numeric `--workers` or `-j` arguments above two; it leaves percentages, defaults and flags embedded inside a package script alone. A nested wrapper or `check --run-command` that inherits the marker does not take another slot. If the marker is dropped and the pool is still full after 30 minutes, a nested wrapper may run without another lock, but only if Linux `/proc` confirms that an ancestor holds a slot in the same pool. This case is logged as `borrowed_slot`; if ownership cannot be verified, the wrapper keeps waiting.

After a week, compare `logs/heavy.log` with worker commands to find bypasses. Each log line includes the command name, wait and run seconds, starting `load1`, and exit code; sum waits per job and compare jobs completed per day and median start-to-merge time against a comparable week before enabling the setting. Treat lower throughput or higher median completion time as a reason to investigate, even if load improves. Also compare the share of samples with load5 above the CPU count, CPU seconds per job, and approval stops and check reruns caused by cut-off commands.

### Worker execution

`worker_mode` is optional, accepts exactly `"rpc"` or `"print"` and defaults to `"rpc"` when omitted. Explicit `"worker_mode": "rpc"` preserves the existing omp worker behavior. Optional `worker_command` must be a nonempty argv list of nonempty strings; print mode requires it. Optional `worker_roles` lists the model role names a submission may name ([Model selection](#model-selection)). RPC work and fix use `omp_command`, never `worker_command`. `omp_command` remains a required nonempty argv list even when unused, but taskwatch does not resolve or launch it in a fully print configuration. No placeholder substitution, shell parsing or vendor flags occur, and print work and fix reinterpret no model or role: a job's frozen `worker_role` changes only the RPC model selector, and a job in print mode cannot carry one.

The host `worker_mode` is the default for every job. A submission may name its own mode with the optional field `worker_mode` (`"rpc"` or `"print"`, [reference](#submit-an-approved-job)); the job freezes it, so a later host change does not reinterpret it. `"print"` needs the host `worker_command` and is refused at submit without one; `"rpc"` on a print host launches `omp_command` as RPC. A job that names no mode follows the host setting as before. A frozen print job whose host later has no `worker_command` fails the attempt and never falls back to RPC. Review has its own [per-job mode](#reviewer-other-than-omp). The `worker_launch` event records the effective mode with the argv.

Print work and fix each launch the configured argv once in the existing job workspace with the [job environment](#job-environment). The exact worker message arrives as UTF-8 stdin followed by EOF: `WORKFLOW.md`, copied inputs, predecessor evidence, approval scope, progress/checklist/brief paths, fix findings and any unfinished-work reminder retain their existing meaning. Exit zero permits deterministic checking only. Stdout, including `PASS` text or reviewer-shaped JSON, is execution evidence, never a verdict. Checks, independent review and existing fingerprint/basis guards still decide acceptance.

The workspace is the per-job Git worktree for code jobs and the per-job `work` directory for source/design jobs; see [work folders](#code-job-work-folders) and [records](#job-records). For a first run, follow [submission](#submit-an-approved-job); reviewer placeholders and file/stdout reply priority are defined in [print review](#reviewer-other-than-omp).

Work/fix attempts durably record the selected mode, argv and executable resolution before launch under the existing attempt/stage guards. Historical attempts without print identity retain RPC meaning. Configuration changes cannot reinterpret a running attempt or attach print to an old RPC conversation; a genuinely new attempt may select and record a different command. Print recovery launches a fresh CLI in the retained workspace with progress and the unfinished-work reminder, without a taskwatch session path, implicit resume flags or cross-job session reuse.

Print workers and print reviewers share one subprocess supervisor. Each invocation has a new process group, concurrent stdin feeding, and distinct attempt-owned stdout/stderr files streamed directly to disk, not accumulated in memory: `logs/work-a<attempt>.stdout`, `logs/fix-a<attempt>.stdout` and matching `.stderr` files for workers. Raw logs remain evidence; error summaries are bounded excerpts. Missing executables, nonzero exits, signals, failed stdin delivery and timeout use existing [step-failure/recovery handling](#recovery-and-decisions), without backend fallback. A process that prints completion but stays alive is not complete.

On the RPC path `rpc_timeout` is an idle limit for each prompt: a progress frame (`message_end`, `tool_execution_end`, `turn_end` or `subagent_progress`) moves the deadline to now plus `rpc_timeout`, in the result wait and in the settle wait, so a session that keeps working is not cut off. A session with no progress frame for `rpc_timeout` seconds times out as before. A fixed total limit of 24 hours per prompt applies however many frames arrive; it has no config key. The prompt acknowledgement keeps its own 120 second limit. `stall_seconds` is separate: it judges the job record's evidence, while `rpc_timeout` judges the RPC session's own frames.

`rpc_timeout` is also the absolute print execution limit, measured from process start across stdin feeding and waiting. Every 15 seconds the existing evidence/progress machinery ticks: evidence heartbeats and log bytes cannot extend the deadline, and log output alone is not progress. Changes to the progress/checklist or declared output files update their progress fingerprint, not stdout bytes. Abort, cancellation, stale attempts/stages, timeout and supervisor failures terminate the process group and reap the leader, including same-group descendants left after leader exit. Existing guarded state updates fence late completion; user-systemd still owns reservation/service cleanup. This is not containment of deliberately detached processes or arbitrary filesystem writes.

Host operators own authentication, network access, loaded rules, model/tool selection and noninteractive permissions. Approval text is not a sandbox. In particular, the job-folder progress, checklist, brief, findings, root-cause and declared public-text paths named by `WORKFLOW.md` can be outside the Git worktree. Prepare narrowly scoped write permissions for the actual authorized files before launch; do not grant the entire job folder or publication permission. Reviewers remain independently read-only except for their required reply destination. Print model controls are vendor/host settings, not omp `@task` or `@slow` role mappings.

The runner prepares `WORKFLOW.md` before invoking the worker. A host-owned launch wrapper can read its exact authorized paths before starting a sandboxed CLI; provision permission for creating the named files as well as updating them. Do not infer permission for sibling files or directories from the approval text.

### Standalone print configurations

These complete `jobs-config.json` examples require neither Hermes nor omp. The synthetic `omp-unused.invalid` argv validates but need not exist. The host must supply the selected vendor CLI on `PATH`, Python/shell utilities where used, and `/srv/example/notify-command`: a real sender implementing [Delivery](#delivery), taking `--to`, `--file` and the generated message path, waiting for channel acceptance and returning the specified JSON. `person.invalid` is a synthetic destination to replace, not an operational account. Configure submission checks separately. These are configuration examples, not evidence of an authenticated model run.

Codex worker and independent schema-constrained reviewer:

```json
{
  "version": 1,
  "slots": 2,
  "stall_seconds": 1800,
  "omp_command": ["omp-unused.invalid"],
  "rpc_timeout": 3600,
  "worker_mode": "print",
  "worker_command": ["codex", "exec", "--sandbox", "workspace-write", "--ephemeral", "--color", "never", "-"],
  "review_mode": "print",
  "review_command": ["codex", "exec", "--sandbox", "read-only", "--ephemeral", "--color", "never", "--output-schema", "{schema}", "-o", "{output}", "-"],
  "deliver_command": ["/srv/example/notify-command", "--to", "person.invalid", "--file", "{message}"],
  "max_reviews": 3
}
```

`workspace-write` alone does not authorize every workflow path outside the worktree. The host must prepare the narrowly authorized workflow writes and reviewer reply destination using its supported policy, rather than assuming the sandbox flag grants them. Check `codex exec --help` for stdin `-`, sandbox modes, `--ephemeral`, `--color`, `--output-schema`, `-o` and host-controlled `--add-dir`; this example does not automatically add directories or approval bypasses. See the official [noninteractive documentation](https://learn.chatgpt.com/docs/non-interactive-mode).

Claude worker and independent structured-output reviewer:

```json
{
  "version": 1,
  "slots": 2,
  "stall_seconds": 1800,
  "omp_command": ["omp-unused.invalid"],
  "rpc_timeout": 3600,
  "worker_mode": "print",
  "worker_command": ["claude", "-p", "--output-format", "text"],
  "review_mode": "print",
  "review_command": ["sh", "-c", "claude -p --permission-mode plan --allowedTools \"Read,Grep,Glob,Bash(git diff *),Bash(git log *),Bash(git show *)\" --output-format json --json-schema \"$(cat \"$1\")\"", "sh", "{schema}"],
  "deliver_command": ["/srv/example/notify-command", "--to", "person.invalid", "--file", "{message}"],
  "max_reviews": 3
}
```

The worker receives its prompt on stdin. The host must configure its model, tools, writable workflow paths and noninteractive permissions without depending on an interactive approval prompt. No `--bare`, permission bypass or auto-approval flag is added: normal host rule/authentication discovery remains intact. The official [headless guide](https://code.claude.com/docs/en/headless.md) and [CLI reference](https://code.claude.com/docs/en/cli-reference) describe bare mode separately: it skips hooks, plugins and `CLAUDE.md` and requires explicit authentication setup. Verify current bare-mode behavior and permissions against `claude --help` on the target host.

### OpenCode stdin adapter

After copying [`examples/worker/opencode.py`](../examples/worker/opencode.py) to the host as `/srv/example/opencode-worker.py`, replace either complete configuration's worker argv with exactly `["python3", "/srv/example/opencode-worker.py"]`, retaining its explicit print reviewer and sender. The host supplies Python 3 and `opencode` on `PATH`, plus its model, authentication, tools and narrowly scoped permissions.

The adapter validates UTF-8 stdin and passes the entire prompt as one positional argument to the documented `opencode run [message..]` interface, using `--` to end option parsing even for a prompt starting with `--help`. It replaces itself with the CLI, preserving cwd, environment, stdout/stderr, process-group ownership and the CLI's exit/signal semantics. It adds no shell, server attachment, implicit resume or permission grant. It does not assume native prompt stdin support or free inference. See the official [OpenCode CLI reference](https://opencode.ai/docs/cli/) and verify compatibility against `opencode run --help` on the target host.

This argv transport is deliberately limited on Linux: every encoded argument/environment entry including its terminating NUL must fit `min(32 * page_size, 128 KiB)`, and all encoded argv/environment strings, terminating NULs and pointer slots plus a 2048-byte reserve must fit `min(ARG_MAX, 128 KiB)`. This conservative check can reject prompts the kernel might accept; the environment reduces available prompt space. Embedded NULs, invalid UTF-8 and size violations fail before execution. A missing CLI or kernel `E2BIG` produces an explicit diagnostic, never truncation, another transport or retry. Synthetic tests establish protocol fidelity only, not vendor compatibility or authentication.

### Model selection

Each RPC process that taskwatch launches (work, fix, and a review in the default `rpc` mode) chooses its model from its own command, and taskwatch binds the job conversation to that model. After the protocol handshake it reads the launched model from `get_state` (`model.provider`, `model.id`), then opens the conversation with `open_session` carrying `sessionDir` and that `provider` and `modelId`, and sends the prompt only after the open succeeded and `get_state` shows the same model. The saved model of a resumed conversation therefore never answers a prompt; the conversation file, its earlier messages and its directory stay as they were. A retry after a usage-limit failure follows the same rule as any other new process; [Rate limits](#rate-limits) say when it is launched.

taskwatch does not read omp's configuration or route between providers. A command that selects a role gets omp's current role order at every launch:

```json
"omp_command": ["omp", "--model", "@task"],
"review_command": ["omp", "--model", "@slow"]
```

`review_command` may instead be the [reviewer launcher](review-launch.md) whose agent definition selects `@slow`. An explicit model (`--model <provider>/<id>`) or a launcher-owned model option keeps its meaning, and a bare `omp` keeps omp's ordinary startup default. A role lists candidates in order and omp takes the first available one, so a first candidate whose quota is used up is still chosen: edit the role order, and the next launch uses it. Print workers and reviewers get no RPC behavior from this.

A job may name the role it needs. Optional `worker_role` in the submission matches `^@[a-z][a-z0-9_-]*$` and must appear in the optional host `worker_roles` list; the role's candidates stay in the omp configuration. Work and fix then launch `omp_command` with the value after `--model` replaced by that role, or with `--model <role>` appended when the command has no `--model`. Review keeps its own command, so `review_command` and an RPC review that uses `omp_command` are unchanged. The frozen role and the effective argv are recorded in the job's `worker_launch` event, and a resume reuses them, so a later host change does not reinterpret a job that exists. An absent or empty `worker_roles` allows no role, an effective `worker_mode` of `print` (host or job) rejects the field, and a role outside the list is refused before anything is stored. A host that sets neither key keeps today's behavior.

The step fails before any prompt, with the transcript untouched, when `get_state` reports no model, when `open_session` is rejected (for example `Model not found`), cancelled or times out, or when the model read back differs from the requested one. It never falls back to the saved model or to a new empty conversation. The omp command must support the public RPC `open_session` model override (`provider` and `modelId` together); it is a documented runtime prerequisite, not a transport version, so protocol v2 alone does not prove it. An older omp has to be upgraded by its operator. The upstream references are [RPC](https://github.com/can1357/oh-my-pi/blob/main/docs/rpc.md) (Model, `get_state`, `open_session`), [models](https://github.com/can1357/oh-my-pi/blob/main/docs/models.md) (role aliases) and the [CLI reference](https://github.com/can1357/oh-my-pi/blob/main/docs/cli-reference.md) (model selection).

### Reviewer other than omp

Set `"review_mode": "print"` to review with a tool that is not omp (Codex, Claude Code, Gemini CLI, or any program). It needs `review_command` and adds no argument to it. The default is `"rpc"`; a host that sets nothing sees no change. Work and fix independently use [Worker execution](#worker-execution); a standalone setup needs both modes set to print.

On a host that keeps `"review_mode": "rpc"`, the optional `print_review_command` (a nonempty argv list of nonempty strings, with the same placeholders) is the command of the jobs that choose print review; `review_command` stays the RPC reviewer there. A host whose `review_mode` is `"print"` uses `review_command` and refuses `print_review_command` at load. A submission may name its own review mode with the optional field `review_mode` (`"rpc"` or `"print"`, [reference](#submit-an-approved-job)); the job freezes it, so a later host change does not reinterpret it. `"print"` is refused at submit when the host has no print command, and a frozen print job whose host later has none fails the review step and never falls back to RPC. `"rpc"` on a print host launches `omp_command` as RPC. A job that names no mode follows the host setting as before. The `review_launch` event records the effective mode and argv of each review.

In print mode the command runs once per review, in the job's folder, with the review message on its standard input. Besides `{guidelines}` and `{review}`, an argument that is exactly `{schema}` becomes the path of the verdict JSON Schema file (a copy of [`docs/launch/review-verdict.schema.json`](launch/review-verdict.schema.json) in the job folder) and exactly `{output}` the path of a file where the tool may write its last message. The reply must be one JSON object that follows the schema; [`docs/launch/taskwatch-print.md`](launch/taskwatch-print.md) is the text the reviewer reads. The schema has the keys the verdict line and the finding lines have in an RPC review, so the same rules decide what is accepted.

taskwatch looks for the verdict in the `{output}` file first, then in the standard output. In each it accepts the object itself (plain, or in a code fence), the object inside a wrapper (`structured_output` or `result` of `claude -p --output-format json`, `response` of `gemini -p --output-format json`), or the last line of a JSON-lines stream that holds it. Whole reply documents and individual JSONL candidates have a 4 MiB parsing bound; oversized single candidates explicitly fail rather than being truncated into a verdict. Raw files are retained, while malformed-reply excerpts in review records are limited to 20,000 characters. It validates the object against the schema and fails the round with the schema path of the first errors (`$.findings[0].severity: 'P9' is not one of ...`) when it does not match. There is no session, so there is no same-session repair: a malformed reply uses its review attempt and the review runs again. A nonzero reviewer exit fails the step unless its stderr holds an explicit terminal HTTP 429 diagnostic, which is a [rate limit](#rate-limits). Deadline, stdin-delivery and supervisor failures remain execution failures even if stderr mentions 429. Both raw streams remain in `logs/review-a<attempt>.stdout` and `.stderr`; both callers use the lifecycle in [Worker execution](#worker-execution).

taskwatch cannot restrict the tools of the other command; see [the limits](review-launch.md#print-mode-limits). Give each tool its read-only flags, as below. These examples were written on 2026-11-02 from the tools' own help or official pages; only `codex` is installed on the host that wrote them, so the `claude` and `gemini` lines are not run here.

Codex ([non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) and `codex exec --help` of version 0.160.0): `--sandbox read-only` (read-only commands), `--output-schema` (the schema file), `-o` (the last-message file), `-` (read the prompt from stdin), `--ephemeral` (no session files), `--color never`. Add `--skip-git-repo-check` for a target that is not a Git repository.

```json
{
  "review_mode": "print",
  "review_command": ["codex", "exec", "--sandbox", "read-only", "--ephemeral", "--color", "never",
                     "--output-schema", "{schema}", "-o", "{output}", "-"]
}
```

Claude Code ([headless](https://code.claude.com/docs/en/headless) and [CLI reference](https://code.claude.com/docs/en/cli-reference)): `-p` reads the prompt from stdin; `--json-schema` takes the schema text, not a file, so a shell reads the file; `--permission-mode plan` and `--allowedTools` limit it to reading; `--output-format json` puts the validated object in `structured_output`. With `--bare` it skips hooks, plugins and `CLAUDE.md` but needs `ANTHROPIC_API_KEY`.

```json
{
  "review_mode": "print",
  "review_command": ["sh", "-c",
                     "claude -p --permission-mode plan --allowedTools \"Read,Grep,Glob,Bash(git diff *),Bash(git log *),Bash(git show *)\" --output-format json --json-schema \"$(cat \"$1\")\"",
                     "sh", "{schema}"]
}
```

Gemini CLI ([headless](https://geminicli.com/docs/cli/headless/) and [CLI reference](https://geminicli.com/docs/cli/cli-reference/)): `-p` appends its text to the standard input and forces non-interactive mode; `--approval-mode plan` is its read-only mode; `--output-format json` returns `{"response": "...", "stats": {...}}`. It has no schema flag, so the reply follows the schema because the message names the file; a reply that does not is a failed round.

```json
{
  "review_mode": "print",
  "review_command": ["gemini", "-p", "Review as the instructions on standard input say, and answer with the one JSON object they describe.",
                     "--approval-mode", "plan", "--output-format", "json"]
}
```

### Commit rules

Optionally add `"commit_rules"`, an object of booleans, to turn on commit message checks beyond the common ones in [checks](checks.md). Unknown keys are a config error. The `init` draft omits it, so a host that sets nothing sees no change.

- `bullet_one_line` (default `false`): a body bullet is one line. A bullet continued on an indented line fails the check of a pull request unit, with `line N continues the bullet on line M`.

```json
"commit_rules": {"bullet_one_line": true}
```

### Language

Optionally add `"language"`, `"en"` or `"ko"`, to choose the language of the card; the headings of the delivery card are `Changed` / `Small problems left` / `Not checked` / `Post-merge CI`, or `바뀐 것` / `남은 작은 문제` / `확인하지 못한 것` / `병합 뒤 CI`. Any other value is a config error. The `init` draft omits it. The key also names the language of the card text: `WORKFLOW.md` tells the worker to write the lines of the brief's `Card` section in that language, and the review prompt tells the reviewer to write each finding `summary` and the items of `not_checked` in it. Without the key, the labels are English and the worker and the reviewer write in the language of the intent.

```json
"language": "ko"
```

### Review limit

Optionally add `"max_reviews"`, an integer from 1 to 5, to set how many reviews one cycle may run. The first review counts, so `1` reviews once and stops for the owner when it fails, and `3`, the default, allows the first review and two more. A submission may carry its own `max_reviews` with the same range. The per-job value wins over the host value, and the host value wins over the built-in default. The result is frozen into the job when it is submitted, so a later change of the host setting does not change a job that exists. A boolean, `null`, a string, a fractional number or a value outside 1 to 5 is rejected, and a submission that carries one is refused before anything is stored. The `init` draft writes the default.

```json
"max_reviews": 2
```

A review is counted when it is reserved, before it starts, and never after it returns. [Recovery and decisions](#recovery-and-decisions) lists what the count includes and how a resume, an older record and a rate limit treat it.

### Check budget

Optionally add `"max_checks"`, a positive integer, to bound the check steps of one cycle. Every check step counts, the first included, whether the command runs or the step reuses the agent's earlier passing `check --run-command`; a passing check does not reset the count. The value is frozen into the job when it is submitted, so a later change of the host setting does not change a job that exists, and the built-in default is 8. The run that reaches the budget is recorded before the job stops at `user_wait/check_budget_exhausted` with `<used> of <max_checks> checks used in this cycle` in the error: a failed check resumes into `fix`, and a pass resumes into the stage it was about to enter. An explicit `resume` opens a new budget, and a landing stop that resumes into `land` keeps the current one. The [base update](#base-update) run of the check command is not a check step; the three-update limit and `check_slots` bound it.

```json
"max_checks": 4
```

### Job environment

Optionally add `"env"`, an object of string keys and string values, to set the environment of every process the runner starts for a job: RPC and print workers/reviewers, check command, runner git/forge commands and enabled install hook. A systemd job starts with a minimal `PATH`, so tools such as `gitleaks` in `~/.local/bin` or omp plugins in `~/.bun/bin` can need entries here. Values are used as written, except in `PATH`, where `~` and `$HOME` expand and `$PATH` stands for the inherited value. No shell runs implicitly. Anything other than an object of strings is a config error; omitting `env` or leaving it empty keeps the inherited environment. The `init` draft omits this key.

```json
"env": {"PATH": "~/.local/bin:~/.bun/bin:$PATH"}
```

### Private /tmp

`TMPDIR` in `env` moves the temporary files of well-behaved tools to disk, but an agent can still write a fixed `/tmp/<name>`, and on many hosts `/tmp` is a size-limited tmpfs in memory that every process shares. A job that fills it can break unrelated programs, and nothing removes what it left.

By default each job step therefore starts with its own `/tmp`. The step unit is started with `PrivateUsers=yes` and `BindPaths=<job folder>/private-tmp:/tmp`, so a write to `/tmp/<name>` lands in the `private-tmp` folder of the job folder, on the disk of the job folder, and the host's `/tmp` is untouched. The folder is created when the step starts. The scan deletes it, read-only subfolders included, as soon as it confirms the step's service is dead, because nothing in it is evidence. A step with the private `/tmp` also runs with `TMPDIR=/tmp`, so a configured `TMPDIR` in `env` does not move its temporary files back to a shared folder; without the private `/tmp` the configured value stays. The same environment reaches the work, check, review and land steps. The [disk floor](#recovery-and-decisions) already covers the folder because it is inside the job folder.

Optionally add `"private_tmp": false` to turn it off. The default is `true` and the `init` draft omits the key. The bind needs user namespaces, since a user manager cannot mount without root. Units use `--service-type=exec` so systemd acknowledges execution rather than a fork. On a host where user namespaces are disabled, `systemd-run` fails a private `/tmp` start: the scan records `start_failed` with the message and a hint naming this key, and does not retry without the private `/tmp`. Set `"private_tmp": false` there. A job folder path that holds whitespace, a colon, a quote or a backslash cannot be passed to systemd, so the start fails with `start_failed` and the reason; use another root or turn the key off.

Inside the user namespace the step keeps its own user and group id, but files owned by other users, including root, show as owned by `nobody`, and `sudo` and setuid programs do not gain privileges. A tool that refuses files it does not own can notice this. This is not a sandbox: the rest of the filesystem and the network stay as before.

### Owner defaults

Optional `<root>/taskwatch/defaults.json` holds standing owner answers for design jobs (`{"version": 1, "defaults": [{"id", "value", "scope": "global" | "<target path>", "source": "<owner words>"}]}`), validated against [`docs/jobs/defaults.schema.json`](jobs/defaults.schema.json). Every design job's work and review messages name the file and its short SHA-256 hash (`Owner defaults: <root>/taskwatch/defaults.json (sha256 <12 hex> | absent)`); see [`docs/jobs/design.md`](jobs/design.md#choicesjson) for the scope precedence and `choices.json` check rules.

### Code job work folders

A `code` job that builds a result works in `state/jobs/<id>/worktree`, on its own branch.

- Base. Before creating a worktree without an explicit base, the runner runs noninteractive `git fetch origin <default branch>` with a 5 second cap; the branch is the one `origin/HEAD` names, or `main`. It starts from `origin/<default branch>`; a failed fetch or missing origin records `base_note: "base may be stale: <reason>"` and uses the local ref. An explicit `base` commit or branch is used without that creation fetch. `base: "@<receipt key>"` retains the original predecessor relationship: a nonlanding predecessor supplies its branch, while a landed predecessor supplies verified immutable squash commit S, not a branch that cleanup can delete. Workspace creation pins the effective base commit. Landing always requires a fresh successful fetch, regardless of the creation fallback; see [Automatic landing](#automatic-landing).
  When both jobs have `land: true`, an unmerged base predecessor at stage `land` supplies its branch tip only if it equals the latest review fingerprint in the same repository. Both workspace and public-text bases pin that accepted commit; see [Chains and gates](#chains-and-gates) for readiness.
- Branch. `<branch_prefix><first 8 characters of the job id>`. Optionally add `"branch_prefix"` to `jobs-config.json` (default `"taskwatch/"`): letters, digits, `_` and `-`, with parts joined by `/`. A resumed job reuses its worktree and branch.
- Cleanup. When a job reaches `done` or `cancelled`, the scan removes the worktree without `--force`; it does not clean up at `deliver_pending`. It keeps the worktree if tracked files have changed, untracked, non-ignored files exist or a submodule is populated. Before removal it copies each existing declared output that cannot be restored from HEAD into `<job folder>/outputs/`. A tracked relative link needs no copy if HEAD can also restore its target through the full link path. If an output resolves outside the worktree or a copy fails, the worktree stays. Other ignored files do not block removal. A successful `git worktree remove` is followed by `worktree prune`; a folder git does not know is recorded as `kept: orphan`. Kept folders say why in `workspace_state` and the scan retries them. The job folder, records, logs, review text and snapshots are never deleted; for a finished job only the tool cache folders under `reviews/*/` are removed from the review rounds. Once a job reached `done` or `cancelled` more than `cleanup_days` days ago (default 14, counted from `ended_at`, else the latest event; a job without either time is never old), the scan also does a deep cleanup once and records `deep_cleanup: "<date> freed <n> bytes"`, shown by `taskwatch show`. It removes, at any depth in the job folder, directories named `node_modules`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `uv-cache` and `pytest-tmp`, and the `reviews/*/worktree` copies; a symbolic link of such a name is left alone and nothing behind it is touched. A job worktree kept as `kept: orphan` is deleted (`removed (orphan folder)`). One kept for modified or untracked files is first saved as `outputs/uncommitted.patch` (`git diff --binary HEAD`) and `outputs/untracked.tar` (untracked, non-ignored files), and only when both are written removed with `git worktree remove --force` (`removed (saved uncommitted work)`); a worktree with a populated submodule is kept, because neither file would hold the work inside it, and on any failure it stays, `workspace_state` says why and the next scan tries again. Records, events, logs, `sessions/`, review text, snapshots, `outputs/` and other `work/` files are never deleted.
- Branch deletion. After a fetch, the branch is deleted only when it is integrated: its tip is in the history of `origin/<default branch>`, or merging it onto that branch changes nothing (a squash merge already holds its content). Otherwise `branch_state` stays `kept` and the scan checks again later. `integrated` means integrated but git refused the deletion. The integration check needs git 2.38 or later (`git merge-tree --write-tree`); on an older git only a branch in the history is deleted.
- Record fields: `base`, `base_note`, `branch`, `workspace_state` (`active`, `removed`, `removed (orphan folder)`, `removed (saved uncommitted work)`, `kept: <reason>`), `branch_state` (`kept`, `integrated`, `deleted`) and `deep_cleanup`, shown by `taskwatch show`. Records from before these fields exist keep their detached worktree and are not cleaned up.

### Job records

A job keeps its checklist, progress and brief files in its job folder (`state/jobs/<id>/`), next to the logs and reviews, not in the workspace. The worker prompt and `WORKFLOW.md` give their absolute paths. The records are therefore never part of a result, and the clean-tree check of a `code` job needs no exception. `WORKFLOW.md` also carries the brief contract and the rules of the job's type from `docs/jobs/`. A job submitted earlier whose paths name `.taskwatch/...` still loads; those paths now resolve inside the job folder as well.

### Submit an approved job

Pass a JSON file to `taskwatch --root <root> submit <file>`. Example:

```json
{
  "receipt_key": "approval-message-1:job-1",
  "approval_source": "approval-message-1",
  "approval_scope": "Create local deliverables only",
  "prompt": "Write the approved deliverable and record execution evidence.",
  "review": "source",
  "target": "/srv/example-target",
  "intent": "/srv/example-inputs/intent.md",
  "spec": "/srv/example-inputs/spec.md",
  "inputs": {
    "work": ["/srv/example-inputs/context.md"],
    "review": ["/srv/example-inputs/review-context.md"]
  },
  "outputs": ["result.md"],
  "check_command": ["sh", "check-result.sh"],
  "checklist": "checklist.json",
  "progress": "progress.md",
  "predecessors": [],
  "expected_wait_seconds": 0,
  "approval_required": false
}
```

`target` must exist. `review` picks the review guidelines the reviewer reads: `code`, `design`, or `source` (a document that cites sources, such as research notes, summaries, or comparisons). Only `code` also runs the work in a Git worktree, because a code review reads the Git diff. A job with `review` `code` or `design` and a work contract needs a spec that follows [docs/spec-template.md](spec-template.md): each of its thirteen `## ` headings is present and answered, or says `n/a: <reason>`. Submit refuses a missing or empty heading by name, and a bare `n/a`. A `source` job and a review-only job skip this check. For these two job types the reviewer's verdict line also carries a `design_check` of eight answers (`root_cause`, `alternatives`, `one_home`, `overlaps`, `needed_now`, `repeated_judgment`, `portability`, `choices`), each `ok`, `finding` or `na` with its evidence; the runner checks only its shape. The review message names `approval_source` and `approval_scope`, so the reviewer can tell an owner decision from a writer's choice and compare the writes of the change with the scope. Output paths are relative to the job workspace, checklist and progress paths to the job folder; none can traverse outside its base. An output names a file: for a `code` job, submit refuses one that is an existing directory of the target, because the check only accepts files and a code job writes its outputs in a worktree of the target. Other jobs write in the job work folder, so a same-named folder of the target does not refuse them. `check_command` runs as argv without an implicit shell; name a shell explicitly only when the approved check needs one. The work must create that check script if it is not already in its workspace. The checklist follows the existing nonempty `items` list of boolean `passes`.

For jobs with a work contract, generated workflow and work, fix and resume messages grant writes outside the workspace only to the configured `progress` and `checklist` paths, `brief.md`, `findings.json`, `root-cause.md`, and the declared public-text files below.

The exact three public-text grants are `pr/<id>/title.txt`, `pr/<id>/body.md` and `pr/<id>/commit.txt` for the declared `public_text` item only.

Instructions enumerate the actual job-specific file paths, including nested configured record paths, not a writable folder or wildcard.

Only parent directories needed for these named files may be created; directory deletion and writes to other job-folder files are not authorized.

All these worker-owned files stay outside the workspace and must never be copied into the committed result.

Findings are written when repairing review findings; root-cause evidence is needed for a finding the review marks with `repeat_of`.

Neither is mandatory for an untouched initial result.

The exception does not include the original prompt, copied inputs, `WORKFLOW.md`, reviews, snapshots, logs, sessions or global state. Review-only jobs receive no worker-owned file exception. Preparing declared public text grants no authority to publish it. Any action outside the recorded scope and named file exceptions still requires the existing wait-before-action approval procedure.

`inputs`, `predecessors`, `expected_wait_seconds`, `approval_required`, `max_reviews`, `land`, `spec_mode`, `worker_role`, `worker_mode` and `review_mode` are optional. Every other example field is required. Each entry of `predecessors` is an existing job's id or `receipt_key` (id first, else `receipt_key`); the stored record keeps the resolved job ids. Derive the receipt key from the approval message and its job number. A repeated key returns the original job even if other arguments differ. The command records the caller's approval assertion; it cannot authenticate the conversation.

`max_reviews` is the review limit of this job. When it is absent the job takes the host setting; see [Review limit](#review-limit).

`spec_mode` is `full` (the default, also for records without the field) or `task_file`, frozen in the job record. Only a code job that builds a result accepts it. `task_file` reduces the spec check to four headings and relaxes five `design_check` answers; [Task-file mode](spec-template.md#task-file-mode) owns the rule.

`worker_role` is an optional omp model role such as `@strong`, matching `^@[a-z][a-z0-9_-]*$` and frozen in the job record. The host must list it in `worker_roles`, and work and fix then launch with that role; a review-only job, a job whose effective worker mode is print, a missing list and a role outside it are refused at submit. [Model selection](#model-selection) owns the substitution, and the other work fields are unchanged.

`worker_mode` is an optional `"rpc"` or `"print"` frozen in the job record; absent means the host `worker_mode`. `"print"` needs the host `worker_command`, and a review-only job and a print job that names `worker_role` are refused at submit. [Worker execution](#worker-execution) owns the behavior.

`review_mode` is an optional `"rpc"` or `"print"` frozen in the job record; absent means the host `review_mode`. `"print"` needs the host print command (`review_command` on a print host, else `print_review_command`) and is refused at submit without one. It applies to review-only jobs too. [Reviewer other than omp](#reviewer-other-than-omp) owns the behavior.

A job with `predecessors` gets one block per predecessor in the work and review messages: its id, job type label (`research` for `review: source`, `design`, `implement` for `review: code`, `review` for a `review_target`), stage, result location (the output files in its workspace, or for a code job the branch `<branch_prefix><first 8 of the id>` in its target), result fingerprint and the path of its `brief.md`. The block is read only: nothing is copied, so input hashes and the review basis do not change, and the spec still says how to use the result.

`approval_required` defaults to `false`. If `true`, the first scan moves the job to `approval_wait` before its first work run. With `predecessors`, the job stays `queued` (wait reason `predecessor:<id>`) until every predecessor is `done`, so the owner has the predecessor's result before the question; a cancelled or `user_wait` predecessor leaves it queued. A job without `approval_required` still starts once its predecessors reach `deliver_pending`. `approve` clears the flag and allows work to start. A later `wait` records the current step for approval.

`approval_scope` is a recorded boundary, not operating-system isolation. The runner's shell tools have the user's permissions; instructions and explicit approval records cannot enforce those permissions.

### Amend

`taskwatch amend <job> <file> --reason <text>` ([command](commands.md#amend)) applies a changed plan to an unfinished job without a new id. It takes the submit document shape with only these keys: `spec`, `intent`, `prompt`, `inputs` and `predecessors`. A key outside the list is refused by name. The approved scope never changes through it: `approval_scope`, `target`, `outputs`, `check_command`, `land`, `base`, `public_text`, `max_reviews`, `worker_role`, `worker_mode` and `review_mode` are refused with a pointer to `wait` and `approve --scope`, which stay the only way to widen the scope. So an amendment needs no fresh approval and appends nothing to `approval_source`; an owner decision it carries must be quoted in the spec or intent, where the reviewer reads it, and the review message lists every amendment and says the scope did not change. A spec can still ask for an action outside the scope: the worker instruction and the independent review stop that, as for any spec.

The submit checks run again on the new values: the spec template for a code or design job, nonempty text, the `work` and `review` input roles, and the receipt tokens of `predecessors`. `predecessors` changes only before the job's first launch, keeps the base predecessor and may not make the job wait for itself. A document that changes nothing is refused.

The record keeps the history. Each changed file is copied, never edited, to `inputs/<role>-<n>.a<seq>.txt` (`intent`, `spec`, `work` or `review`, the index in the list, the amendment number) with an exclusive create, and the old copy stays on disk. `input_hashes` follows the current files, so `verify_inputs` still passes. The prompt lives in the record, not in a file: the event holds its old and new hash. One `amend` event holds `seq`, the reason, `stage_before`, `stage_after` and, for each changed key, the old and new sha256 (`inputs.<role>` and `predecessors` hash their list). The review basis hashes the current intent and spec, so a changed spec or intent makes the earlier check and review stale by the existing rules; delivery and landing compare the basis as before.

| Stage at amend | What happens |
|---|---|
| `queued`, `approval_wait` | The files are swapped. Nothing restarts and a closed gate stays closed. |
| `user_wait` | The files are swapped and the stop stays; the owner resumes as before. |
| `work`, `fix` | The unit is stopped and the same stage starts again in the same session. The message lists each amendment with its reason and a bounded diff of `spec` and `intent`. |
| `check`, `review` | The unit is stopped. A changed `spec`, `intent`, `prompt` or `work` input goes to `fix`, so the worker adapts before a review is spent; a `review` input alone goes to `check`. A review-only job starts its review again. |
| `land`, nothing published | The unit is stopped, the landing state is cleared and the job is routed as `check`. |
| `land`, branch or pull request published, no merge intent | The unit is stopped and the job returns to `fix` on the same branch and pull request with a return record of reason `amended` in `land_state.returns`. It spends no `ci_fix_max` round. |
| a recorded merge intent or squash commit, `deliver_pending`, `done`, `cancelled` | Refused: a later change is new work. |

A stopped step is stopped the way a step hands over to the next: the amendment closes the attempt (`ended_at`), so the running step can no longer write, and the scan stops its unit before it launches the next step.

Review counts are never written by an amendment: `reviews_used`, `review_cycle_start`, `check_cycle_start`, `max_reviews` and `recoveries` stay as they are, and a review that was running stays counted, as every launched review does ([Recovery and decisions](#recovery-and-decisions)). If the amendment would send a job to `fix`, `check` or a review while `reviews_used` has reached `max_reviews`, the job does not move: the files are swapped and it stops at `user_wait` with `wait_reason: amend_review_exhausted`, the stage it would have gone to as `resume_stage`, and an error that names the amendment and the spent reviews. The limit is never extended; an explicit `resume` opens a new cycle as for any stop.

### Public text

Code jobs that build a result accept an optional `public_text` list with at most one publication unit covering the complete job result.

The item shape remains `{"id": "pr1", "base": "<ref>", "head": "HEAD"}`; `head` defaults to `HEAD`, and `id` is lowercase letters, digits and hyphens.

A repository that requires the squash commit to be the pull request title with a blank body lets the item add `"blank_squash_body": true`. The key is optional and, when present, must be `true`; it is stored only when declared, so existing job records stay valid and a unit without it keeps the mandatory squash body.

The item's external `base` resolves and is pinned at submission, where it must equal the job's effective base or submit refuses it. After submit the text range starts at the job's current base, so a base correction on resume or amendment moves the range with it, for the text and for the commit message rules alike, and the stored unit base is not read; the unit `head` must resolve to the complete result `HEAD`.

When the job `base` is `@<receipt key>`, the item's `base` takes the same `@<receipt key>`. The stored item keeps the reference, and workspace creation resolves both bases to one commit: the predecessor's accepted branch tip, or its verified landed S (see [Code job work folders](#code-job-work-folders)). Submit refuses an item receipt reference different from the job base. A literal commit or ref is refused until the predecessor result resolves to an immutable commit: a nonlanding predecessor must have passed checks and review, while a landing predecessor must have an accepted tip or verified landed S. When it resolves at submit, a literal item base equal to the effective job base stays accepted.

Partial ranges, alternate heads and several publication items are rejected; equivalent refs are accepted by resolved commit identity.

Independent pull requests require independent jobs; stacked jobs use the job-level `base` and `predecessors` described in [Chains and gates](#chains-and-gates), not multiple publication units in one job.

The worker writes `pr/<id>/title.txt` for the pull request title, `pr/<id>/body.md` for its evidence and known limits, and `pr/<id>/commit.txt` for the squash commit body, which is mandatory unless the item declares `blank_squash_body`.

`commit.txt` is body-only, not a complete commit message and not an optional description; the proposed squash subject comes from `title.txt`, so its first nonblank line must not repeat the title. When the item declares `blank_squash_body`, the file must still exist but must be blank (empty or whitespace only), and the squash message is the title alone.

All three files live in the job folder, never in the work folder.

The check rejects missing or blank required texts (a blank `commit.txt` only when the item does not declare `blank_squash_body`, and a nonblank one only when it does), an empty commit range, or invalid text and commit message shapes; [Checks](checks.md#public-text-evidence) owns validation, generated fingerprints, read-only snapshots, reviewed copies and historical status.

Preparing or copying reviewed text does not publish, push, merge or authorize landing.

The check command must exit `0`. Required outputs and a nonempty passing checklist must also exist after the command finishes. Minimal checklist:

```json
{"items": [{"passes": true}]}
```

No other checklist item fields are required. A `false` item, missing file, invalid JSON, or empty list blocks progress. The independent reviewer returns exactly one verdict JSON line followed by findings, for example:

```text
{"verdict": "PASS", "blocking": false, "reviewer": "independent-review", "checked": "the diff against the spec", "not_checked": "runtime behavior"}
No blocking findings.
```

A FAIL, malformed verdict, missing input, or blocking finding prevents `deliver_pending`. See [review records](checks.md#review-records) for the shared contract.

#### Job records

The paths here are relative to `<root>/taskwatch/state/`. Use `taskwatch --root <root> show [<id>]` for an authoritative read or `taskwatch --root <root> scan` for normal scheduling and recovery. Read [What needs the owner](#what-needs-the-owner) for the list identities and wake conditions; do not edit storage files to acknowledge an item.

Submission copies and hashes intent, spec, and role-specific inputs. The original prompt is kept intact. `jobs/<id>/state.json` is the sole current full snapshot, in a version-2 envelope with a positive revision and a SHA-256 checksum covering both the revision and all job fields. `jobs-store.json` records the format, stream generation and job-id-to-receipt membership. Receipt keys are immutable and globally unique. An indexed missing or corrupt snapshot is an error, not an absent job; unindexed folders left by input copying are not jobs. Corruption blocks scheduling rather than allowing a job to start or pass.

Writers share the existing reentrant state lock. Each save validates its affected snapshot, membership and unseen committed event tail, rather than rereading obsolete full snapshots or unrelated jobs. A cold load validates the indexed current snapshots. `job-changes.jsonl` holds checksummed version-2 events with generation, sequence, job id, revision and only the needs projection: stage, wait reason, wait/approve/resume entry count, predecessors and last event time. Every successful save emits an event, including an unchanged projection; needs identities, not save count, determine a wake. Full event/review histories remain in current snapshots and may grow. The small log grows linearly with saves; there is no automatic rotation or bound on total disk use.

A save writes and fsyncs a restrictive same-directory temporary snapshot, then atomically publishes and syncs `jobs-pending.json`, a small prepared transaction containing the temporary basename, revision/digest, exact event bytes and any new receipt membership, never another full snapshot. It replaces and syncs the snapshot, publishes new membership if needed, appends and fsyncs the event, then removes the pending marker and syncs its directory before returning success. These files are **not** independently updated atomically. Failure before the pending marker leaves the old state authoritative and may leave an unreferenced temporary file. Failure after publication is uncertain to the caller: the next locked authoritative read or mutation rolls the transaction forward, validating its revision, digest and sequence. An already matching event is synced again, not duplicated; receipt retries retain the original identity. Torn final events are preserved beside the log before repair. No external operation runs in storage recovery.

On first authoritative `show`, normal `scan` or mutation without a format marker, the writer validates every committed legacy snapshot once, including checksums, versions, typed fields, ids and receipt invariants. It preserves a torn suffix, stages latest states and one initial projection per job, syncs them, and publishes the index last. Interrupted pre-marker migration accepts only artifacts matching the exact validated legacy latest states; conflicts or orphaned v2 files without a legacy source fail closed. Empty roots initialize the same format.

After cutover, `jobs.jsonl` and `jobs.cursors.json` remain untouched historical backups: no dual writes, automatic deletion or movement. Stop old workers and watchers before replacing binaries; an old binary is not a supported v2 writer. Back up the index, current states, change log and pending/temporary files together with writers stopped or under the same lock. Rollback means restoring a consistent pre-migration backup with every process stopped, not running an old writer against v2 files.

If validation refuses a stable file or migration conflict, inspect the command error and scan service journal; do not remove the marker or adopt orphan files. Restore a consistent backup with all processes stopped rather than bypassing checksums or receipt checks. Keep copied inputs and execution evidence when backing up the job folders, as well as the other state ledgers.

`needs` remains unlocked and read-only: it follows committed version-2 projection bytes, whose format is unchanged, and loads validated, revision-matched current snapshots for rendered jobs, required gate predecessors and new finished candidates classified by the [wake policy](#what-needs-the-owner). Classified snapshots are cached by generation, job id and revision. It rechecks the event boundary, generation and every rendered or classified snapshot before returning. A selected newer snapshot without its committed event defers the result only when a matching pending marker exists, preserving the incoming cursor; a non-wait call explains how to recover with `show` or normal `scan`, while a wait keeps polling. A watcher never repairs a crashed writer. Until the next normal locked read/scan recovers it, an unpublished transition need not be visible. A stable snapshot/event mismatch without a matching pending marker is corruption.

Cursors remain opaque nonnegative integers, now identifying the v2 generation and committed byte offset. Retained v2 cursors resume precisely. Legacy byte-only and stopgap-generation cursors, future offsets and offsets splitting a committed line conservatively replay current actionable and finished jobs with an explanation and a new cursor when a result is returned; waits still apply the [wake policy](#what-needs-the-owner). This is a one-time cutover replay, not a new wake policy. First-use `needs` never migrates: legacy or staged files without a marker produce error code 1 and an instruction to run `show` or normal `scan` once. A genuinely empty root returns no items and cursor 0 without writing; a waiting watcher observes the first published generation normally.

Each job has `state/jobs/<id>/`, a separate workspace, copied inputs, a `WORKFLOW.md`, and execution evidence. Code jobs use a git worktree on their own branch; see [Code job work folders](#code-job-work-folders). Results are not merged or installed unless [automatic landing](#automatic-landing) was explicitly enabled at submission.

#### Review-only jobs

Replace `outputs`, `check_command`, `checklist`, and `progress` with one `review_target` to review something that already exists. There is no work stage and no check; the job starts at the review step, in the target directory itself.

```json
{
  "receipt_key": "approval-message-1:review-1",
  "approval_source": "approval-message-1",
  "approval_scope": "Review only; change nothing",
  "prompt": "Review this change against the intent and the spec.",
  "review": "code",
  "target": "/srv/example-repo",
  "intent": "/srv/example-inputs/intent.md",
  "spec": "/srv/example-inputs/spec.md",
  "review_target": {"commit": "HEAD"}
}
```

`review_target` is exactly one of `{"files": ["relative/path"]}` (files under `target`) or `{"commit": "<revision>"}` (resolved to a full SHA when the job is submitted). `inputs`, `predecessors`, `expected_wait_seconds`, `approval_required`, and `max_reviews` work as for other jobs.

The verdict is the result. A parsed `PASS` or `FAIL` is recorded and delivered; a `FAIL` does not start a fix, because there is nothing to fix. An answer with no acceptable verdict line, or a target that changed during the review, uses its review attempt and reviews again, up to `max_reviews` attempts in all; after that the job stops for user judgment (`review_exhausted`). The review record and job state are in `show <id>`.

### Automatic landing

The optional submission boolean `land` defaults to `false`, including for historical jobs. Nonlanding jobs retain local-result delivery and need neither `gh` nor an install hook. `land: true` requires a result-building `review: code` job, exactly one complete-result `public_text` declaration and nonempty `approval_source` and `approval_scope`. It is the caller's assertion that the recorded authority covers publication, merge and any enabled install hook, not authentication of a conversation or keyword matching of natural-language scope. Neither worker output nor an accepted PASS grants that authority. Existing `approval_required` gates still apply; editing live files cannot make a historical job landable.

The checked `text_contract: 2` marker is generated after work/check/review, not accepted as a caller `public_text` key. Landing shares delivery's acceptance checks: accepted PASS, clean code fingerprint, declared-output digest, basis and guideline hashes, unchanged checked texts, snapshot digest and accepted check identity/log hash. Only reviewed snapshot publication bytes are used.

#### Draft CI before review

For a repository with `ci_before_review`, the order is the usual GitHub one: work, the local check, publication of the branch as a draft pull request, CI, then the independent review. The check step routes a landing job to the deterministic `land` step, which pushes the deterministic `<job.branch>-land` branch, creates a draft pull request whose body is the single line `CI is running on this draft pull request.`, waits for CI on that head under the L5 rules, and only then sends the same result to the review. The draft title is the written `title.txt`; the reviewed text is not published yet. The green identity is kept, so the review does not ignore CI that already passed, and each draft check opens its own window while a retry of that check keeps it. CI fix and review budgets are separate: a fix round spent here does not spend a review, and a review fix that changes code runs CI again before the next review.

The draft CI wait holds no repository lock and no landing reservation. The push, the base guard, a base update and the draft pull request creation run under the lock as before; the lock is released before CI is observed, and the scan stops counting a job that waits on draft CI (`land_state.draft_unlocked` names the attempt) as a landing job of its repository, so another job of the same repository can land meanwhile. The wait pushes nothing and only reads or reruns CI on its own head, and a main that moves during it is handled at the reviewed landing, whose base guard, base update, push and CI run under the lock again. A restarted unit takes the lock first and reuses the published head and pull request.

After an accepted review, landing publishes the reviewed title and body, marks the pull request ready, starts the review bot window and observes CI in a bounded window for that accepted cycle. A retry of the same cycle keeps its window. The review must cover the result and texts before publication; [Base update](#base-update) describes what it covers when main has moved.

A failed CI conclusion returns the job to `fix` on the same branch and pull request while `ci_fix_max` rounds remain. The job events and `land_state.returns` record the reason, pull request number and round, the failing checks of the observed CI (name, workflow, conclusion, run, at most 10) and, for at most 3 failing Actions runs, the failed step and the last 80 lines of each failed job's log, saved as `logs/ci-fix-<round>-<job id>.log`. The fix message lists them, so the worker reads the files instead of asking for the log. A log read that fails or times out is recorded as unreadable and does not block the round; a failing commit status has no log. The next cycle checks the fix, publishes changed content on that branch, and observes CI again. With the same main, changed content normally appends to the published head; a move follows [Base update](#base-update). A text-only change to an already published result normally keeps the head and edits the same pull request. Exhausted budgets, an unregistered or cancelled check, a timeout, an infrastructure failure and a post-merge failure park for the owner. `land_review_stale` remains for absent landing authority, a unit shape that is not one complete-result publication, or a change after the merge. Taskwatch never closes the pull request to resolve a stop.

#### Concurrent landing CI

The optional host key `land_concurrent_ci` is an object from repository identity (`host/owner/name`, the same canonical spelling as `ci_before_review`) to `true` or `false`; omitting it keeps today's behavior, and the `init` draft omits it. With `true`, the L5 CI wait of a reviewed landing releases the repository lock and the scan's reservation when no other landing job of the repository changes a path this job changes, so a disjoint job can push, merge or wait on its own CI meanwhile. The changed paths are those of `git diff --name-only --no-renames` from B to R for this job and from the job's base to the worktree `HEAD` for each other job that has reached landing (stage or `resume_stage` `land`, not merged); a job whose paths cannot be read counts as overlapping. `CHANGELOG.md` counts as changed unless the default branch commits `CHANGELOG.md merge=union` in `.gitattributes`. A CI that is already green keeps the lock.

The lock is taken again, with the reservation, before the review bot window and the merge, and L6 refetches main under it: a moved main applies a base update and a new head restarts CI, so every merge is still tested on the main it lands on. A job that waits for the lock counts as a landing job, so a scan launches no job into a busy lock. A job launched in the window of one scan pass, while another landing retakes the lock, ends without a stop and returns to the repository queue, so the owner sees no stop for it.

#### Base update

Landing updates a moved default branch when Git can merge M and R from B cleanly, even if both sides touched the same path. It runs `git merge-tree --write-tree --name-only -z --merge-base=<B> M R` and checks the resulting commit with the accepted `check_command` in a detached worktree before publication. Ignored paths from the job worktree are symlinked there unless the merged tree already contains them; the job worktree is never rewritten. The run uses a host check slot and parks as `land_base_update_failed` on a nonzero exit, timeout or failure to run. A real merge conflict parks as `land_base_moved` with Git's conflict paths and no automatic resolution. At most three base updates apply per landing start; fixing the result against the same main does not spend another update. A start is the accepted base plus the owner `resume` count, so an owner `resume` after the limit stop gets a fresh budget, while a branch that keeps moving within one start still stops.

A `land_base_update_failed` park stores `resume_stage: fix` in the same compare-and-set, so the owner still sees the stop once and one resume sends the job back to the worker instead of repeating the same land. The fix prompt names the new main `M`, the exit code and the log path, and includes the owner's resume notes; the fix, check and review run again through the normal path and the next land retargets the updated base. That route applies when no pull request exists yet, or when the published pull request still has a `ci_fix_max` round, the same branch and pull request conditions as a failed CI round. A job that already recorded a squash `S` or a merge intent keeps `resume_stage: land`, because the merge decided the lineage and a landed result is not rebuilt.

On `resume` after `land_base_moved`, a squash landing returns to `fix` if publication has not started. The worker sees the stop detail, including any conflict paths, and is asked to rebase onto or merge the current default branch and resolve conflicts. Before checking the repaired result, the runner fetches the default branch and uses its `git merge-base` with the result for the job and public text range. The next landing starts a fresh transaction with a new three-update budget. The same reset applies to a `land_base_update_failed` fix before publication. Once publication has started, `land_base_moved` still resumes at `land`, with a fresh budget of three base updates.

The accepted review still covers R and its texts, not the combined bytes; the combined tree must pass the job check and CI for its published head. A CI or bot fix is combined with freshly fetched main, not a superseded main. A new base uses parent M and a published branch is rewritten only with `--force-with-lease` pinned to its observed owned head. Changed content on the same updated base normally appends to the published head. When the tree and main are unchanged, promoting a green draft keeps the head. A new head restarts per-head CI and bot observation, and the same pull request must follow it. A transaction with `merge_method: merge` never rewrites or replays the accepted result, because that would drop the worker's commits; a moved base parks as `land_base_moved`.

The optional host key `land_conflict_fix` is an object from repository identity (`host/owner/name`, the same canonical spelling as `ci_before_review`) to `true` or `false`; omitting it keeps the behavior above, and the `init` draft omits it. With `true`, a real merge conflict of the base update (`land_base_moved` with conflict paths) does not park: it returns to `fix` at once in the same job and spends one `ci_fix_max` round, under the condition of the `land_base_update_failed` route (no pull request yet, or a round left, no recorded `S` or merge intent; otherwise the stop stays). The job events hold a `base_conflict` event, `land_state.returns` a `ci_failed` record with phase `base`, and `land_state.base_conflict` the default branch commit `M` and the conflict paths. The fix prompt names `M` and the paths and asks for one merge commit of `M` that resolves them, not a rebase. Once the result contains `M`, the job and public text range start at `M`, so the check judges only the job's own commits and the merge commit. The next review is a delta round whose scope is `git show --remerge-diff` of that merge commit plus the commits after it ([Re-review scope](checks.md#re-review-scope)); a result without such a merge commit gets the usual rules. The same key makes `git merge-tree` run as `git --attr-source=<M> merge-tree ...` on Git 2.40 or newer, so a `CHANGELOG.md merge=union` committed on the default branch decides CHANGELOG merges whatever the target checkout holds; older Git keeps the plain call.

The host key `"land_base_update": false` disables automatic base updates: a moved base parks or a stacked predecessor replay applies. The default is on and the `init` draft omits it. The value is frozen when the landing transaction starts.

#### Review bots policy

Review bots are optional and selected per repository in host configuration. Omission leaves existing landing behavior unchanged; `init` omits these keys:

```json
"review_bots": {"forge.invalid/owner/repo": ["review-app"]},
"review_bot_wait": 600
```

Repository identities use the same canonical, case-insensitive `host/owner/name` spelling as install hooks. Each configured value is a nonempty list of app slugs (lowercase letters, digits and hyphens). Repeated slugs identify one app and share one completion outcome. `review_bot_wait` is a positive integer number of seconds, default 600, not a boolean; its value is frozen in `land_state.bot` when landing starts. The app list is read from the current host configuration at each CI and bot observation, so a configuration change reaches a job already landing on its next observation: `land_state.ci_bots` records the list that observation used and `land_state.ci_green` keeps the identity and list of the observed green. An app added after CI first becomes green starts that head's bounded window; a later selection change reuses the existing window end. A bot observation stores the selection that recorded it, so changing the app list neither invalidates an accepted observation nor its disposition. Changing another repository's configuration does not affect this job.

After non-bot CI first becomes green for publication head H and the pull request is ready with its reviewed text, landing polls the configured apps every 20 seconds until each app's head-H check runs all complete successfully or the frozen window ends. Early completion does not wait out the window. The persisted deadline survives recovery and configuration edits; a new head gets a new window. Each app records `complete`, `fallback:absent`, `fallback:timeout` or `fallback:not_success:<conclusion>`; a completed non-success falls back immediately. Fallback uses the accepted independent review and never overrides known P0/P1 findings. Configured optional bot checks are excluded from L5 CI, but required bot checks retain normal CI behavior.

Landing reads all review-thread pages on completion or fallback, and again after the final CI digest check before the head-pinned merge. A root must have GraphQL author type `Bot` and an exact configured app login, accepting either the slug or `slug[bot]`; a suffix alone, humans and lookalikes do not qualify. Outdated unresolved threads remain findings. A thread with more than 100 comments parks `land_interrupted` rather than truncating evidence. Strip HTML comments and details blocks, then parse only an anchored `P0:` through `P3:` on the first nonblank visible line; missing, malformed or unsupported priority is P2. New resolved threads are ignored. A tracked thread stores its resolution: a resolved, non-deferred P2/P3 is closed and leaves the followup, while a P0/P1 or a retained deferral stays open until an explicit disposition. Edited content creates a fresh observation; promotion to P1 restores the blocking gate.

Open findings enter the existing fix, check and independent-review path while a review remains. An exhausted budget with known P0/P1 parks at `user_wait/review_exhausted` with `resume_stage: fix`; resume opens the normal review cycle, not an extra hidden allowance. At exhaustion, P2/P3 are durably deferred in one followup, `bot-followup:<job-id>`, including when P0/P1 still block. The list references original review findings rather than copying them, survives restart and republish, and cannot be closed by an unjudged worker claim. Missing referenced evidence prevents merge. Bot observations spend no independent review attempts and never override a newer independent failure or stale acceptance evidence.

Workers record each active bot finding as `fixed` with a check-verified commit, or `not_fixed` with a nonblank reason in [finding records](checks.md#finding-records-and-repeated-rules). The independent reviewer sees the exact conditional public reply bytes and explicitly accepts each disposition with a standalone `BOT_DISPOSITION rN.Fk: accepted` line. Print reviewers place these lines inside the existing `checked` string. A generic PASS is insufficient. Changed worker dispositions or reply bytes return to check without posting.

The owner must judge **every bot `not_fixed` reason**, regardless of severity. After independent review, landing parks at `user_wait/bot_reason_approval`, showing the exact reasons and their digest. Accept only that set with `resume <job> --reason "BOT_ACCEPT <digest>"`; an ordinary resume, a stale digest or an independent PASS does not accept reasons. Rejection means correcting the worker record and obtaining fresh check/review evidence, or cancelling. Owner acceptance is bound to the full candidate bytes; source edits or increased priority reopen the gate.

`land: true` asserts caller authority for these configured-bot replies as well as PR publication and merge. Only landing posts, using reviewed bytes and root-comment reply endpoints. A rejection gets one `Not changed in this PR: <reason>` reply. A verified fixed thread gets no reply if resolved after the new-head bot completion or fallback window; if still open, it gets one `Fixed in the latest head of this pull request.` reply. The worker's fix commit stays on the job branch and is never named, because only the published head is public. Deferrals get no replies. Mentions are neutralized before review, and hidden thread/kind markers support viewer-authored, exact-body reconciliation. No resolution mutation or bot-learning guarantee is added.

Reply and PR-edit intents precede writes. An unknown acknowledgement with no exact readback parks `land_interrupted`; a distinct owner resume authorizes one retry, not an automatic duplicate. After an accepted bot fix, landing creates H' with the new accepted tree and parent H, fast-forwards the same publication branch, observes the same PR's new head, and applies the exact newly reviewed title/body. A foreign remote head or unexpected PR text stops. Per-head CI and bot windows restart; dispositions and the one followup survive. Squash remains head-pinned and delivery still requires tree(S) equal to the newly accepted tree.

The delivery card combines the accepted review's P2/P3 findings with open or deferred bot findings of those same priorities, deduplicated by round and finding id. The full brief keeps the accepted independent verdict and review scope, but its finding count and remaining-finding list also include every open bot observation, including P0/P1 before deferral. The delivery review text still reads that accepted review rather than a later bot observation. Deferred entries name their severity, summary and followup id; open entries are not labeled as deferred. The card's existing six-item, 160-character and `+N` bounds remain; the full brief retains every open or deferred entry with its location and URL even after a newer review, without the usual CLI line cap. Land facts expose app outcomes and followup id/count. Localized `Not checked` entries explain fallback and the residual race: new bot feedback can arrive after the final read but before merge. No atomic absence guarantee is claimed.

`Not checked` is an informational limitation, not a waiver or an additional blocker. Landing can continue on fresh accepted code evidence only when the priority gate permits it. Manual resolution alone never dismisses a tracked P0/P1.


#### Host install command

The optional host `jobs-config.json` key `install_commands` is an object from repository identity (`host/owner/name`, as printed by `forge.Repository`) to a nonempty argv list of nonempty strings. Keys are case-insensitive in the host, owner and repository parts, must contain exactly a host, owner and repository without a URL scheme or `.git` suffix, and cannot duplicate another key after case folding. Each entry uses the same argv validation as `install_command`; invalid identities, null entries and invalid argv are configuration errors at load time. An empty object is valid and disables installation for every repository.

```json
"install_commands": {
  "forge.invalid/owner/tool": ["approved-installer", "--sha", "{sha}", "--target", "{target}"]
}
```

When `install_commands` is an object, landing selects only the transaction repository's entry; no entry freezes installation as `disabled`, with no fallback to `install_command`. This explicit opt-in replaces host-wide selection, including for plain wrappers whose source cannot be recognized. Omitting the mapping or setting it to `null` retains the legacy host-wide `install_command` list, which defaults to `null` (disabled); the generated `init` configuration omits both `install_command` and `install_commands`. Existing frozen land records retain their command and hash; introducing the mapping must preserve their selected argv, or those transactions stop as `land_hook_changed`.

Both forms are host configuration, not a shell command or per-job executable override. Include `{sha}` for the full observed squash commit S; optional `{target}` expands to the persisted absolute repository target, which is also the working directory. A legacy wrapper configuration is `"install_command": ["approved-installer", "--sha", "{sha}", "--target", "{target}"]`.

A recognizable pinned source is an argv element that is a `git+https` or `git+ssh` URL ending `@{sha}`, or an HTTPS GitHub archive URL containing `{sha}`. Its host, owner and repository must match the transaction origin and its expanded pin must be S, otherwise execution is rejected. Any other argv is a host-trusted wrapper: its contract is to verify the target's origin and exact S before installation, never install a mutable checkout. Source verification follows argv shape, not a mode flag. taskwatch does not prove wrapper correctness or infer it from the executable's name.

Only the selected hook identity, expanded argv and hash are frozen for the transaction, including when the hook is disabled. Changing another repository's entry does not affect it. A change to the selected argv, including enabling or disabling it, parks as `land_hook_changed`; resume cannot adopt a replacement. Restore the frozen selection or cancel. Execution uses the job environment, noninteractive stdin, captured exit/log and an independent 300 second timeout, with no implicit shell. This is separate from L5's CI deadline.

#### Worktree setup commands

A new job worktree has no ignored dependency folders, so the repository's own tools (`ruff`, `eslint`, `tsc`) are missing when the worker runs its check. The optional host `jobs-config.json` key `worktree_setup_commands` is an object from repository identity (`host/owner/name`, the same canonical spelling, case folding and duplicate rule as [`install_commands`](#host-install-command)) to a nonempty list of steps. A step is an object with `argv`, a nonempty list of nonempty strings, and an optional `cwd`, a relative folder inside the worktree that defaults to its root. An absolute `cwd`, one that is `.` or contains `..`, a missing `argv` and any other key are configuration errors at load.

```json
"worktree_setup_commands": {
  "forge.invalid/owner/app": [
    {"cwd": "core", "argv": ["poetry", "install", "--no-interaction"]},
    {"cwd": "frontend", "argv": ["npm", "ci"]}
  ]
}
```

After the worktree is created and before the worker starts, the steps of the job's repository run in order. The repository is the one `origin` names; a target without an origin that parses to a configured identity runs nothing, as does a repository without an entry (the default). Each step runs without a shell, with the job environment, no stdin and a 1800 second timeout; while a step runs the job's evidence is refreshed every third of `stall_seconds`, so a long install is not a stall. Its output goes to `logs/setup-<n>.log` in the job folder. A step that fails, times out or cannot start stops the job with its number, exit code and log path; `logs/setup.done` is written only after the last step succeeds. The selected steps are frozen on the job record when the worktree is prepared, so a later config change does not reinterpret a started job. When an interrupted or failed setup is resumed, the frozen steps run again from the first one; a worktree whose setup finished is not set up again. The [base update](#base-update) check links ignored paths of the job worktree into its tree, so it uses the same dependencies.

#### Lifecycle L1 through L8

The deterministic `land` step runs in the existing transient service, not a model, and emits evidence heartbeats every 15 seconds. R is the accepted result commit, T its tree, B the accepted base, M freshly fetched `origin/<default branch>`, H the publication head and S the observed squash commit.

1. **L1, accepted identity.** Require the shared freshness evidence, contract-2 snapshot and one entire-result unit whose head/tree is R/T. Before publication stale evidence returns to check. After publication, changed evidence or reviewed text returns to check and review on the same branch and pull request, preserving H, the PR and the CI observation. Only a post-merge change or a cause the job cannot fix parks as `land_review_stale`, preserving identity.
2. **L2, base.** Require a successful fetch and M=B, or M exactly equal to a declared same-repository predecessor's successfully landed S with tree(B)=tree(S), verified final tree and successful installation when configured. Other base moves try [Base update](#base-update) first. When no publication head, push intent or squash exists and no update applied, a stacked job whose base predecessor completed verified landing and installation may replay its own diff onto M if S is an ancestor of M. Run `git merge-tree --write-tree --no-messages --merge-base=<B> M R`, then make one commit with the reviewed squash message and parent M. Update both bases to M and return to check with a fresh review cycle; publication requires new check and review evidence. Conflicts in that replay park as `land_replay_conflict` without changing the worktree; unsupported Git, an empty replay or two replays since the last owner `resume`/`approve` park as `land_base_moved`. No stale-fetch fallback or automatic content resolution.
3. **L3, publication head.** Construct H with `git commit-tree T -p M`, using the accepted publication text: the written `title.txt` and `commit.txt` for a [draft CI](#draft-ci-before-review), the reviewed ones after the review; a unit that declares `blank_squash_body` uses the title alone. A `merge_method` of `merge` publishes the accepted result R itself as H, so the merge commit keeps the worker's commits. Verify its parent/tree (R's tree for a merge) and persist H plus commit metadata before pushing the deterministic `<job.branch>-land` branch. Retries reuse that object, not a new timestamp. An absent remote ref permits a normal same-H push before publication, equal H resumes, and foreign H parks as `land_head_changed`; no blind force push. See [Base update](#base-update) for a checked replacement head.
4. **L4, pull request.** Search all PR states by exact repository/head/base before creating. A [draft CI](#draft-ci-before-review) creation is a draft pull request with the written title and the single draft body line; after the review the same PR gets the reviewed title and body and becomes ready. Reuse only one matching H, title, body and deterministic evidence footer; creation uses `--body-file`. Move a `blob/<sha>` or `raw/<sha>` link to H only when H holds the same blob as the reviewed commit. If a base update changes that reviewed path's bytes so the link cannot move, stop as `land_pr_mismatch` before publishing the link; use a link to an already published revision instead. The reviewed `body.md` and its digest stay unchanged; `land_state.body_rewrites` records the number of moved links. Duplicate, edited or CLOSED-unmerged PRs park as `land_pr_mismatch`; ambiguous lookup parks as `land_interrupted` without creation. Persist the PR number/URL, never generate replacement prose or a replacement PR.
5. **L5, CI.** Persist `started_at` and absolute `deadline=started_at+rpc_timeout` at the first observation after PR creation or reconciliation. A [draft CI](#draft-ci-before-review) observation runs before the review on the draft head; each draft check and each accepted review opens its own window, and a retry of the same check keeps it. After the reviewed text and readiness the final gate opens that window for its accepted cycle and starts the bot window. Query registration immediately and every 20 seconds while something required is absent, up to 120 seconds after the window opened; missing registration after that grace parks. Running work outranks a missing required check, so a gate that waits for other jobs is waited for. A repository proven to have no CI is accepted as `none` after the same grace: the head has no check run, commit status or workflow run (configured review apps excluded), no check is required, the head tree has no `.github/workflows/` file, GitHub lists no workflow (a disabled one counts) and the PR base commit has no check run or commit status. A failed read proves nothing. Poll registered pending work every 20 seconds within that deadline. Require all registered checks/status contexts and all PR CI workflow runs for H, including optional workflows, to finish with a passing conclusion, with at least one successful CI workflow run. Completed `neutral` and `skipped` conclusions pass as GitHub's required checks admit them; cancelled, timed out, failed, action-required, stale, startup-failure and null conclusions fail. No required checks is acceptable only with nonempty successful CI; missing, stale, empty or failed evidence is not green, except the proven `none` above, and evidence without a successful workflow run stays not green even when every conclusion passes. Each observation uses the current `review_bots` selection and stores it; a saved green identity holds only for the selection that observed it, and a prior digest without a recorded selection migrates with the frozen bot list it used. The identity records the head and the stable identity of each passing check, so a re-report, a new id, status or attempt, a changed order or a newly added successful check keeps the saved green, while a disappeared check or a different head stops as `land_ci_failed`; a conclusion that is no longer passing fails the observation before the comparison. When the final observation before merge sees a changed selection, landing runs the bot completion gate within the existing window, then refreshes the accepted base, pull request identity, acceptance evidence and CI before merge.

   Review app check-run handling and its separate observation window follow [Review bots policy](#review-bots-policy).
6. **L6, merge.** Immediately fetch/recheck M, apply [Base update](#base-update) again if eligible, and check exact PR H/base/text, mergeability, supported capabilities, readiness and green CI identity. A saved `none` counts as that identity with no checks; the absence proof is read again here, and CI that has appeared since is judged like any other. Validate the written title under the existing message rules; the deterministic ` (#n)` suffix that GitHub appends is never measured, so a title that passed the review-time check cannot fail here. Request head-pinned direct squash or merge according to `merge_method` with the reviewed snapshot commit body (an empty body file when the unit declares `blank_squash_body`); only observed MERGED with full S is success. Refusal parks as `land_merge_failed` or a specific mismatch. Exit zero, a queue, auto-merge or unknown outcome is not success; no `--admin` or protection changes. A bot gate that waited repeats every one of these preconditions before the squash, and a base update restarts publication, CI and that gate instead of merging.

   The final bot-thread read and known-finding gate follow [Review bots policy](#review-bots-policy).
7. **L7, final tree.** Persist discovered S before fetching and verifying tree(S)=T (the updated tree when a [base update](#base-update) applied) and that current `origin/<default branch>` contains S; record that observed main SHA too. The tip tree is not compared, because a change that lands after S moves the default branch without touching S. A main without S, or a different tree for S, parks as `land_tree_mismatch` with the merge visibly retained, no installation, rollback or replacement PR.
8. **L8, install and deliver.** After L7 and [post-merge verification](#post-merge-verification), run only the approved frozen host hook or proceed if absent. Successful installation or no hook reaches `deliver_pending`, then the existing card/send-once/unknown-delivery policy. [Normal cleanup](#code-job-work-folders) follows delivery.

The CI expected set is protection/ruleset required checks plus everything registered for H after registration grace, using the latest attempt for each run. A workflow suppressed by path or other filters that never registers cannot be discovered through this evidence; landing does not claim to prove such a workflow ran.

One rerun round freezes all then-failed H Actions run IDs. Each ID's intent is saved before `gh run rerun --failed` and spends that ID's budget even if acknowledgement is lost. Recovery may issue unissued members of that frozen round, never add IDs or repeat issued intents. A frozen run failing again or a new failure after the round is a fixable CI failure: while `ci_fix_max` rounds remain, landing returns to fix on the same branch and pull request instead of stopping, and the next cycle observes CI again. A deadline expiry, an unregistered check, a cancelled or timed-out run, a non-rerunnable failure or an exhausted CI fix budget parks as `land_ci_failed`. Automatic restart cannot reset the deadline. A distinct explicit owner resume from that stop may open a fresh observation window/grace only after revalidating H/base/text, retaining the same transaction/PR and consumed rerun budgets. The L5 rerun round and window end at the merge; the merged commit has its own window below and no rerun round.

The optional host key `ci_rerun` is an object from repository identity (`host/owner/name`, the same canonical spelling as `ci_before_review`) to `"failed"` or `"infra"`; omitting it keeps `"failed"`, which reruns every failed run as above, and the `init` draft omits it. With `"infra"`, landing reads the jobs and steps of each failed run before it freezes a round. It reruns only when no failed job has a failed step of the workflow's own: a job that failed without a failed step, or only in GitHub's `Set up job` or `Complete job` step, lost its runner. A failed workflow step, such as a test assertion or a screenshot diff, returns to fix at once without `gh run rerun`, under the same `ci_fix_max` rule, and one such run sends the whole round to fix. The value is read when the round is first observed.

A failed read of CI state, such as an HTTP 502 from `gh`, is no observation: L5 and post-merge verification poll again inside their deadline and stop as `land_interrupted` only after three failed reads in a row. A repository mismatch is not a read error and stops at once.

#### Post-merge verification

A merged pull request is not finished work: the squash commit S must pass the CI of the default branch before the host install runs. After L7, landing reads the Actions runs registered for S and counts only runs with event `push` on the repository's default branch, together with the check runs and commit statuses registered for S, under the same verdict rules as L5. A `pull_request` run for the same SHA, a run for another branch and any other event prove nothing about the merged commit, and neither do the optional check runs of their suites or the optional commit statuses, which are not read as part of it; a check run counts only when it belongs to a counted push run or is required. The configured review apps are excluded as in L5, using the selection the merged transaction already recorded. The observation is persisted as `land_state.post_merge_ci` with the SHA, the app selection, the evidence and the window.

The first observation starts an absolute deadline of `rpc_timeout` seconds, the same limit L5 uses, and polls a registered unfinished run every 20 seconds inside it. Landing re-observes at the end of a 15 second registration grace, or at the deadline when it is shorter, and records `post_merge_ci: none` only when that observation still has no push run, which means no push workflow registered for that commit. A run that registers inside the grace is judged normally, so a failure there stops the installation. A missing required check next to an unfinished run or check is waited for. With an install command, `none` is also withheld when S has a required check that was reported but has not passed, or misses a required check that the commit it was merged onto (its first parent) carries or may still get from an unfinished push run: landing then keeps polling every 20 seconds until the deadline, whatever the checks report meanwhile, judges a run that registers by the same rules, and otherwise stops as `land_post_merge_failed` naming the check, without installing. A later resume window keeps that expectation. A required check that only pull requests run records `none` as usual. A failed read of the base is retried like the other reads and never counts as such a check. With an install command, a failed, cancelled, neutral-only, missing-required or unfinished observation parks as `user_wait/land_post_merge_failed` with the SHA and the offending runs or checks; installation never starts from that state. When the frozen install status is `disabled`, nothing is installed and the merge cannot be undone, so the same observation never stops the job: it records `post_merge_ci` as `success`, `none`, `failed` (a failed, cancelled, neutral-only or missing-required observation) or `unfinished` (still running at the deadline), and the [delivery card](#delivery) names the result and the failing runs.

A `land_post_merge_failed` stop keeps S, the merge and the whole transaction. A distinct explicit owner resume opens one new observation window for the same S after the L7 checks, and a run that still fails parks again without another window. Landing never pushes the branch, edits the PR or merges again from this stop. The window covers only the merged commit's CI: an install retry after a successful observation does not observe CI again.

Landing records `land_state.verified` only when both parts hold, the post-merge CI for S with its evidence, and the install outcome `succeeded` or `disabled`; the CI part must be `success` or `none` when an install follows, and is any recorded status (`success`, `none`, `failed`, `unfinished`) when install is `disabled`. A failed or unknown installation keeps the transaction at `land_install_failed` under [Host install command](#host-install-command).

Head pinning does not atomically pin the merge base: an external writer can move the default branch after L6. A move that leaves S in the branch is accepted, because S and its own tree are what prove this merge; a branch without S, or a different tree for S, fails L7 and prevents installation, while a completed merge cannot be undone. Repository serialization protects only taskwatch and cooperating processes, not arbitrary external writers.

#### Reconciliation, stops and restart

`land_state`, default empty and frozen with the job snapshot, retains phase/transaction identity, R/T/B/M/H (`T` is the updated tree after a [base update](#base-update), and `base_updates` keeps each B, M, previous T and merged tree), the `returns` list with each return's reason, PR number, round and head, repository/default branch, review/check/text/snapshot digests, deterministic branch and operation intent, PR identity, CI IDs/deadline/rerun budgets, S/observed main, the post-merge CI window/evidence, the `verified` record, frozen hook/argv hash/outcome/log and last error. Writes use existing attempt/stage CAS, `Jobs.save`, state lock and Store prepare/recover; the v2 current snapshot remains authoritative, with compact projection events rather than a second landing ledger. Storage recovery never performs external actions.

Every external write has a durable intent before invocation and an observed outcome afterward. Recovery queries the exact remote H and saved/discovered PR. OPEN requires all guards again; MERGED resumes L7, never a second merge; CLOSED-unmerged stops. After a saved create intent, even a successful all-state lookup with zero matches remains unknown and parks as `land_interrupted`. A distinct explicit owner resume repeats the lookup and, only if still zero, authorizes one create by atomically consuming that resume entry's token with the next create intent. Automatic restart or replay of that entry grants no new create.

Install outcomes are `not_started`, `started`, `succeeded`, `failed` and `unknown`. Persist `started` before invocation; nonzero exit is `failed`, interruption or timeout is `unknown`, and confirmed exit zero is `succeeded`. Installation runs only after [post-merge verification](#post-merge-verification) recorded `success` or `none`. Failed/unknown outcomes park as `land_install_failed` with the concrete outcome and never automatically replay. Each distinct explicit owner resume entry authorizes one retry of the frozen argv after rechecking S/T/current main; its token is persisted and consumed atomically with `started` under attempt/stage CAS. Restart or replay of the same entry cannot grant another retry; a later distinct owner resume can. Success skips the hook even if delivery fails later.

Landing stops use `user_wait` with `resume_stage: land` and retain their facts for `show`/`needs`; use existing `resume` or `cancel`, not a generic retry option. A changed accepted evidence or reviewed text, or a CI failure the job can fix, does not stop: it returns to fix, check and review on the same branch and pull request, and only exhaustion, infrastructure failure or a cause the job cannot fix parks. Resume does not approve changed external input or publication content: those require existing check/review. After merge, freshness failure retains S and parks, never requeues a new publication, merge or install. Unknown result delivery still requires explicit acceptance of duplicate-message risk before resending the card.

Replay records `land_state.replay` with the original base, onto commit, result, new tree and commit before moving a clean worktree. Restart completes that saved intent before freshness checks, accepting only the original result HEAD or the saved replay HEAD; any other HEAD or dirty worktree parks as `land_review_stale`. The saved commit is reused, then the intent is cleared atomically with both new bases and the check/review-cycle reset. A base update records the checked head and its inputs in `land_state.base_update` before publication. An interrupted check has no passing intent; a retried push reuses the checked object only if its inputs still match. If the result or publication evidence changed, landing checks the new candidate against current main and uses the observed owned head for the lease, even if the previous push's response was lost.

Scheduler reservations and an inherited nonblocking lock use the canonical real Git common directory, not target spelling, so aliases and linked worktrees share the same key. The lock also covers orphan subprocesses and other taskwatch roots. Each landing attempt acquires it before L1, including a resume that starts at L7. A job without an install hook releases the lock after L7 and before observing post-merge CI; a job with a hook retains it through CI and installation. The scheduler reservation is separate: a land unit holds it until confirmed dead, including when its job has already moved to another stage or parked, except while it waits on draft CI ([Draft CI before review](#draft-ci-before-review)), on post-merge CI without an install hook, or on the CI of a reviewed landing under [`land_concurrent_ci`](#concurrent-landing-ci) (`land_state.unlocked` names the attempt). Fix, check and review units hold no landing reservation, so the job queues again when it returns to land. Stale or cancelled attempts abort child process groups. Long operations run outside the global state lock.

The original `@receipt` relationship is durable. Workspace bases follow [Code job work folders](#code-job-work-folders); start and landing waits follow [Chains and gates](#chains-and-gates). Multiple predecessors order jobs, not automatically combine branches.

### Timer entry point

Install the scan timer with the units that `init` stages; see [Installation](#installation). The timer is the fallback and keeps its five-minute schedule. A scan also runs two seconds after a step ends and after `submit`, `approve` and `resume`, through `systemd-run --user --on-active=2s`; a failed wake only prints a warning. A failed step does not wake, so the timer spaces its retries.

`taskwatch --root <root> init --unit-dir <empty-unit-staging-directory>` writes `agent-taskwatch-scan.service` and `.timer` without installing, reloading, or enabling them. Existing files are refused. The service calls the standalone `scan` with the current interpreter and explicit root. Inspect the staged files and replace the existing service only as part of an approved installation. Run `systemctl --user daemon-reload` after installing it. Confirm the timer is enabled and active, and confirm linger with `loginctl show-user <user> -p Linger` if jobs must survive logout. Run these installation steps only on the intended host with approval.

`scan` is a short scheduler, not a resident dispatcher. It reserves the job attempt durably before invoking `systemd-run --user`. The deterministic `taskwatch-<id>-a<attempt>.service` name allows a later scan to find a start whose acknowledgement was lost. `taskwatch run <id> --attempt <n>` is an internal step command; do not run it alongside the service.

### Installation

Do these steps in order on the intended host. Stop at the first failure.

1. If `<root>/taskwatch/jobs-config.json` already exists, add `deliver_command` to it before running `init` (see [Delivery](#delivery)); `init` validates existing config without changing it. Fresh installations can keep the init-then-edit order below.
2. Stage the units: `taskwatch --root <root> init --unit-dir <empty-unit-staging-directory>`. This also writes `jobs-config.json` if absent. Nothing is installed or enabled.
3. Edit `<root>/taskwatch/jobs-config.json`, including `deliver_command` (see [Delivery](#delivery)).
4. Inspect the staged `agent-taskwatch-scan.service` and `.timer`, install them into `~/.config/systemd/user/`, then run `systemctl --user daemon-reload`.
5. Enable the timer with `systemctl --user enable --now agent-taskwatch-scan.timer`. Confirm it is enabled and active, and confirm linger with `loginctl show-user <user> -p Linger` if jobs must survive logout.
6. Submit jobs with `taskwatch --root <root> submit <approved-job.json>`.

### Reinstall after the rename

The distribution is `agent-taskwatch` and the units are `agent-taskwatch-scan.service` and `.timer`. The command `taskwatch` and the import package `taskwatch` keep their names. On a host that runs the old units, with no job running:

1. Install the new distribution with `uv tool install --force <checkout>`; the old tool directory no longer matches the name.
2. Stop and disable the old timer: `systemctl --user disable --now hermes-taskwatch-scan.timer`, then remove the old `hermes-taskwatch-scan.*` files from `~/.config/systemd/user/`.
3. Stage new units with `taskwatch --root <root> init --unit-dir <empty-unit-staging-directory>`, install them, run `systemctl --user daemon-reload`, and enable `agent-taskwatch-scan.timer`.
4. Point `review_command[0]` in `jobs-config.json` at the new tool directory, then run `uv tool uninstall hermes-taskwatch`.

### Delivery

The `init` draft sets `deliver_command` to `["false", "{message}"]`, which intentionally cannot send. An attempt with this draft stops for user judgment, so replace it before enabling the timer.

`jobs-config.json` requires `deliver_command`: a list of nonempty strings run as argv without a shell. Exactly one argument must be the whole string `{message}`; it is replaced with the absolute path of the generated message file. The destination is a literal argument written in this command, not the job's `target` (a workspace path). Example, with a synthetic destination:

```json
"deliver_command": ["hermes", "send", "--to", "discord:#synthetic-channel", "--file", "{message}", "--json"]
```

Choose a configured Hermes target with `hermes send --list`.

Hermes is optional. Without it, provide a sender executable for your channel and configure its argv instead, for example `["notify-command", "--to", "person.invalid", "--file", "{message}"]`. The sender must wait for the channel server's response and implement this contract: stdout must contain exactly one JSON object, with no diagnostic text around it. Write diagnostics to stderr. Both streams and the exit code are recorded. For example, exit 0 with `{"success": true, "message_id": "synthetic-message"}` confirms sending. Every other outcome is unknown, including a nonzero exit with a readable JSON `error`: a timeout or partial send may already have delivered content.

For a job at `deliver_pending`, `scan` runs this step under the state lock after the old unit has been released. It writes `delivery.txt` and `delivery-review.txt` in the job folder, records the attempt as `started` with the message file and the SHA-256 of `delivery.txt`, then runs the command with a fixed 60 second timeout. `delivery.txt` is the card and nothing else: the conclusion from the worker's `## Card`, a blank line, then only the lists that have content under their [`language`](#language) headings: the worker's bullets (`Changed`), one bullet per P2 or P3 finding of the last review that has a `summary`, worst first (`Small problems left`), and the items of the reviewer's `not_checked`, split on `; ` (`Not checked`), and, for a landing whose install is `disabled`, one line with the post-merge CI status and the names of its runs that did not succeed (`Post-merge CI`). A list shows at most 6 bullets of at most 160 characters; a seventh shows as `+N`. The message has no paths and no pick block, so it stays under Telegram's 4096 characters. The full decision brief is composed on read by [`brief`](commands.md#brief), which lists its contents and exit codes.

Before sending, the result fingerprint, declared output content digest including Git-ignored files, review basis and checked text evidence must match the accepted PASS, using the same acceptance policy as landing. Changed, missing, or unreadable evidence normally returns to `check`, spending the existing recovery budget; exhaustion stops at `user_wait/result_unstable`. After publication, stale evidence parks as `land_review_stale`; after a recorded merge it retains S and never requeues into another publication, merge or install.

After scheduling work and result deliveries, each scan sends one short stop notice for every new `user_wait` or `approval_wait` entry through the same `deliver_command`, timeout, and success contract. `notice-<index>.txt` names the job, first prompt line, stage, wait reason, error, and resume/approve/cancel commands. Attempts are reserved in `notices` under the state lock before sending. The sender runs without that lock; only its notice result is merged into the latest snapshot, so unrelated jobs can finish while it waits. No outcome causes an automatic retry or changes the stage. Interrupted attempts become unknown. `delivery_unknown` receives a separate notice, never a result resend.

For result delivery, success needs exit code 0, a JSON object with a truthy `success`, no `error`, and a present `message_id`. Then the job becomes `done` and is never sent again. Success means the command reported acceptance; it is not a read receipt. A response with only `skipped` is unknown, not done.

- Every non-confirmed outcome (including a readable `error`, timeout, unreadable output, signal, ambiguous response, or an earlier attempt still `started`) moves the job to `user_wait` with reason `delivery_unknown`. It is never resent automatically. Hermes provides neither lookup nor an idempotency key.
- `resume <id>` restores `deliver_pending` for one new send and keeps the attempt history; an interrupted `started` attempt is recorded as unknown. Resume only when a duplicate message is explicitly accepted, because the earlier message may have been delivered. `cancel` prevents further sends.

### Checking a result before it ends

[`check`](commands.md#check) shows what the check step would reject about a result before the job ends; its output, options and exit codes are in the command reference. `WORKFLOW.md` names the command in its End section as the last step before the agent finishes.

`WORKFLOW.md` and the work and fix messages tell the worker to run only the tests that cover what it changed while working, not the whole test suite and not the job's check command. They also tell it to put no short timeout on a test or check run, because a slow host is not a failure and a cut-off run is lost and restarts from the beginning (with the omp bash tool: `timeout: 0`). The check command runs once for the committed result: `check <job> --run-command`, with no timeout, is that run when it passes just before the agent finishes, and the check step reuses it instead of running the command again while the result, intent, spec and guidelines are unchanged; otherwise the check step runs it once and keeps the output as the evidence, as [checks](checks.md#job-checks) describes. The review message names that record with the command, its exit status and its log as the test evidence for the result fingerprint; it does not claim that the command ran the whole suite, and the reviewer runs only targeted tests.

### Chains and gates

A job type is a label derived from `review` and `review_target`; it names the contract in [docs/jobs](jobs/brief.md) that `WORKFLOW.md` carries. There is no job type field in a record or a submission.

| Job type | Fields | Result | Checked by code |
|---|---|---|---|
| research | `review: source` | `result.md`, `claims.json`, `sources/` | source check (when `outputs` has `claims.json`), checklist, brief |
| design | `review: design` | `design.md`, `choices.json` | `choices.json`, `check_command`, checklist, brief |
| implement | `review: code` | committed branch | the repository's tests as `check_command`, clean commit, brief |
| review | `review_target` set | the review record | none (no work stage) |

Publishing is a gate, not a job type. The common chain is research, a gate, design, a gate, implement; a small change can skip the first two, and a design job with `claims.json` in `outputs` includes its own research.

The submit rule for a caller that sends ordered units under one approval:

1. Submit the units in order, each with the receipt key `<approval message>:<n>` and `predecessors` naming the unit before it by its receipt key or id. A successor lists each predecessor's result, so no pasted path is needed. For a stacked code unit use `base: "@<predecessor receipt key>"`; submit adds that job to `predecessors` when missing. If both jobs have `land: true`, the successor starts when its base predecessor reaches `land` after accepted review, before its squash commit S is recorded. An unprepared successor arriving after merge waits for `deliver_pending` or `done`, so installation cannot consume its recovery budget. Once its workspace is prepared or active it keeps working even if that predecessor returns to check, fix or `user_wait`. Other predecessors and `land: false` successors keep waiting for `deliver_pending` or `done`; `approval_required` still waits for `done`. Multiple predecessors order jobs, not combine branches. Units without ordering can be submitted together without `predecessors`.
2. A unit that needs the owner's decision on an earlier result (a design before its implementation) carries `approval_required: true`. It stays queued until every predecessor is `done`, then waits in `approval_wait` with the brief of the predecessor ready. Show the owner the output of `taskwatch brief <predecessor>`, then pass the owner's reply to `approve --reason`, preceded for picks by one line `PICKS: ok` or `PICKS: <id>=<key|text> ...`. The reply is appended to the approval source, so the worker and the reviewer see it as the owner's decision.
3. A unit whose `spec`, `intent` or `inputs` must be a predecessor's output cannot be submitted early: those files are copied and hashed at submit. Submit it after the output exists.
4. A cancelled or stopped predecessor leaves an unstarted successor queued; `needs` lists it as blocked. A started successor whose base predecessor is cancelled or missing parks as `predecessor_cancelled`, releasing its unit only after confirmed death; cancel or resubmit it, since resume cannot revive that predecessor. A predecessor in `user_wait` does not stop work already started. After accepted review the successor waits at stage `land` with no unit and `wait_reason: predecessor:<id>` until every predecessor is `deliver_pending` or `done`, after merge, tree verification and installation. This wait holds no slot, target, repository reservation or landing lock.
5. A cancel can carry a link, so a changed chain needs no cancel of the successor and no resubmit: `cancel <job> --reason <text> --superseded-by <job>` or `--landed-as <sha>` writes it into the `cancel` event ([commands](commands.md#cancel-wait-approve-and-resume)). The scan, the worker message, the work folder base and `needs` follow it through one function, so a superseded predecessor is replaced by its replacement (and that one by its own, along a chain) and a hand-landed one counts as `done`. `--superseded-by` needs an existing job of the same target and refuses a loop. `--landed-as` needs a commit in `origin`'s default branch after a fetch. An unstarted successor of a hand-landed base predecessor starts from that commit; a started one is not parked as `predecessor_cancelled` and stays on the existing [stack replay](#automatic-landing), which can still park it at its own landing. A started successor whose base predecessor is superseded by a live job is not parked either: it keeps the base it started on, the cancelled job's tip, and its landing still reads the cancelled job, so the stack replay does not apply to it; cancel it and resubmit if it should move to the replacement. The approval gate and a code review's check of design picks follow the replacement too. A cancel without a link, or a record from before links, behaves as item 4 says.
6. Arm one `needs --wait --from <cursor>` for the room instead of one `watch` per job.

### What needs the owner

`taskwatch --root <root> needs` lists what waits for the owner and prints an opaque integer `cursor`. Pass it unchanged to `--from`; do not calculate it from file size. It is read only: no lock, nothing written, derived on every call. See [Job records](#job-records) for generation and cutover replay semantics, and [commands](commands.md#needs) for usage.

Sections: `GATE` (a job in `approval_wait`: with `predecessors` it names them and their briefs and counts the decisions in their `brief.md`, or the picks of a design predecessor with the reply template `ok | <id>=<key> | text`; otherwise it shows the reason), `NEEDS YOU` (a job in `user_wait`: reason, review round, open findings, rules that repeated in earlier reviews), `BLOCKED` (a queued job or a predecessor-waiting `land` job behind a missing, cancelled or `user_wait` predecessor) and, only with `--from`, `FINISHED SINCE THE CURSOR` (a job that is `done` now and was not at the cursor, with its verdict, decision count and open findings). At most 20 jobs are shown. A non-wait call keeps listing finished jobs regardless of the wake policy.

`needs --wait --from <cursor>` waits for a new `GATE`, `NEEDS YOU` or `BLOCKED` item, or a newly finished job that needs attention; [commands](commands.md#needs) lists its options. An item is `(job, stage, reason, entry)`, where `entry` counts the job's `wait`, `approve` and `resume` events, so a job that is answered and then stops again for the same reason wakes the watcher, and a re-save of the same stop does not.

A newly finished job stays quiet only when its latest review is a `PASS` accepted by `job_findings.accepted` with at least one of `ok` or `final` equal to `true`, that review has no findings, its brief passes `brief.problems` and has zero decisions, and, for a design job, `choices.json` is valid and has no picks. An absent or unknown verdict, an unaccepted or failed review, any remaining findings, owner decisions or design picks, and missing, unreadable or invalid review, brief or choices content wake conservatively. Job-store corruption is still an error, not a content problem converted into a wake.

For a result-building code job, brief file and line pointers are checked against the accepted result commit, not the current target checkout or a worktree that normal delivery cleanup may remove. Job-folder evidence remains available as a fallback for paths absent from that commit. Missing result commits, invalid pointers and malformed briefs still wake conservatively.

`--include-done` makes every newly finished job a wake trigger and is valid only with `--wait`; `--wait` always requires `--from`. On a wake, the capped list prioritizes new triggering items, then current waiting items, then clean finished jobs, so a clean completion cannot displace the reason for waking. Clean finished jobs may appear alongside a trigger without triggering a wake themselves. If more than 20 items need attention, use `show` to inspect the omitted jobs before re-arming: the returned cursor covers the whole committed boundary, not only the displayed items. Wake filtering does not change [result delivery](#delivery): the configured delivery command still sends every card unchanged, including for quiet completions.

Flags, exit codes and how to re-arm after each exit are in [commands](commands.md#needs). Keep only one watcher per room instead of one `watch` per job:

```python
terminal(
    background=True,
    notify_on_complete=True,
    command="taskwatch --root <root> needs --wait --from <cursor>",
)
```

The list is a hint; re-read the state with `show` before acting ([commands](commands.md#show) describes the record and its derived `activity` key). See [Job records](#job-records) for storage, recovery and cursor cutover. Landing stops expose the concrete reason and retained PR, merge and install facts; inspect `land_state` with `show` before resuming or cancelling. An example skill for this loop is in [`examples/hermes/skills/taskwatch/SKILL.md`](../examples/hermes/skills/taskwatch/SKILL.md).

### Recovery and decisions

The job retains its parallel slot through work, checks, review, fixes and active landing. A shared-folder job locks its target across these stages; a result-building code job has an independent worktree, but active landing additionally reserves its canonical repository through install (see [Automatic landing](#automatic-landing)). Predecessor waits at `land` release all execution resources as described in [Chains and gates](#chains-and-gates). Unrelated work can still start.

Dead or reboot-interrupted runs resume only after the old service is known to have stopped. An unknown service outcome requires user judgment. Unchanged progress and output content first produces a stall suspicion; an unchanged scan at least 300 seconds later stops the service and recovers. Log growth alone is not progress. Expected waits delay stall recovery.

A job still awaiting its first confirmed launch waits with `wait_reason: disk_low` when the job folder has less than 10 GiB free. With the private `/tmp` disabled, the same floor applies to the shared temporary filesystem: `TMPDIR` from the job environment when set, otherwise the system temporary directory. A refused start does not waive the floor, even after `resume`; a job that has started does not need to meet it again.

When a run is found dead and either filesystem is measured at less than 2 GiB free, the scan does not relaunch. It parks the job as `user_wait` with `wait_reason: disk_full` and `error: disk_full: <path> has <n> bytes free, the floor is <bytes>`, and uses no recovery. Free space, then `resume` the job.

If the scan cannot locate a required temporary directory or measure a required filesystem, it records `disk_unavailable` and the error rather than treating the space as low or sufficient. First starts and automatic recovery are retried on later scans without spending recovery or review budget while waiting. A deferred recovery keeps its step reservation. The 2 GiB recovery reserve still covers the job folder and shared temporary filesystem regardless of the private `/tmp` setting.

Three consecutive failed recoveries stop for user judgment. A passing check resets that recovery budget and nothing else. A work, fix or check failure uses only this budget and never a review.

The check steps of one cycle also have their own budget, `max_checks` (default 8, see [Check budget](#check-budget)). It counts every check step, a validating pass included, so a job whose check alternates between pass and fail cannot loop through check forever: the run that reaches the budget is recorded and the job stops at `user_wait/check_budget_exhausted` with the used and allowed counts, and an explicit resume opens a new budget. An older record that has no check cycle starts one at its current check record instead of charging its history.

The independent review has its own budget: at most `max_reviews` attempts per cycle, the first included. The scanner reserves each attempt in the locked write that launches the review, so a crash, a reboot, a stall, a lost start or a stale answer cannot hide one: every launched review uses one, whether it ended with a verdict, a malformed answer, an interrupted run or a result that went stale. The one same-session repair of a malformed reply is part of its attempt. An answer with no accepted verdict reviews again directly while an attempt is left and parks at `user_wait/review_exhausted` when none is; it never starts a fix. A `FAIL` or blocking verdict starts a fix only when a later review is still available, so the last permitted review that fails parks at `review_exhausted` without a fix. A result or review basis that changed during a review returns through `check` before the next reserved review. A parsed `PASS`, and the parsed verdict of a review-only job, are delivered whatever the count. Review rounds are numbered across the whole job and never restart, so finding ids `r<round>.F<n>` stay unique. `show <id>` prints `max_reviews`, `reviews_used`, `review_cycle_start` (an index into the retained review records), `review_inflight` (the attempt that holds a reservation its review has not completed), `max_checks`, `check_cycle_start` (an index into the retained check records) and `retry_not_before`.

A substantive failed review with a finding that carries `repeat_of` stops the job at `user_wait/root_cause_required` before anything else runs; the reviewer marks the same unresolved defect there, and a shared rule id alone never stops a job. The root-cause note it asks for is keyed by those finding ids and described in [checks](checks.md#finding-records-and-repeated-rules). When the same review also reaches the limit, `root_cause_required` is the reason and the stop notes both.

An explicit `resume` opens a new review cycle at the saved stage: it sets the count to zero, starts the cycle after the last review record, opens a new check budget after the last check record, clears the recovery budget and keeps every review record and event. A job that stopped at `review_exhausted` after a failed review resumes into `fix`; one that stopped for answers without a verdict resumes into `review`. `wait` and `approve` keep the cycle. Nothing else resets it: not a passing check, a scan or a restart.

`amend` keeps the cycle: it never changes the review or check counters ([Amend](#amend)).

A record written before this accounting has `fix_rounds` and no review fields. It is decoded as it is read and never rewritten. Its review cycle begins at job creation or the latest explicit resume, and its count is the number of unique review launches in that cycle when the events prove a complete history (every review record has its launch, and a running review has its own), without the launches that ended in a terminal 429. The stored `fix_rounds` is a lower bound and never the count itself. A launch-free cycle proves zero use only for a never-started job or an explicitly resumed job that has not executed in the new cycle, when the job is queued or awaiting approval and the fix-round lower bound is zero. Approval-only events and a previous cycle's unit awaiting scanner release do not spend the new cycle. Otherwise, an empty or incomplete cycle history counts as exhausted before another model call: a job at `fix` or `review` parks at `user_wait/review_exhausted` for an explicit resume, and any other stage reaches the same stop at its next review. Its `max_reviews` is 3, whatever the host sets later.

A fresh review uses `docs/review/` profiles and the existing verdict JSON contract. Fingerprints and review basis are computed by code; changing either invalidates the earlier pass.

```sh
taskwatch --root <root> wait <id> --reason "Unapproved external write"
taskwatch --root <root> approve <id> --reason "approval-message-2" --scope "Exact approved scope"
taskwatch --root <root> resume <id> --reason "Approved a new fix cycle"
taskwatch --root <root> cancel <id> --reason "User cancelled"
```

Wait and cancel fence late output immediately. The scanner confirms service termination before reusing the slot, target or landing repository reservation. Approval resumes the saved step; an explicit user resume outside landing opens a new review cycle and a new recovery budget. Resuming a landing stop preserves the accepted review and its review budget; a distinct resume entry authorizes only the specific persisted create, CI observation or install retry described in [Automatic landing](#automatic-landing), not new content or another review cycle. Commands do not send messages themselves; scans send results and stop notices. Landing reconciles only its persisted exact external identities; arbitrary worker actions and unknown result deliveries are not reconciled.

`approve --reason` appends `Gate <date>: <reason>` to the approval source; the original approval stays and the worker and reviewer see both. `approve --scope` records a replacement approved scope. Omit it to preserve the original scope, such as an initial approval wait. Do not use a broader scope than the user actually approved.

After checks and review pass, an eligible job with `land: true` enters `land`; all others enter `deliver_pending`. Successful verified landing and install, or no configured hook, then reaches `deliver_pending`, not `done`; see [Delivery](#delivery).

### Rate limits

A terminal HTTP 429 of a model call ends the step without using a recovery or a review. For RPC, the finished prompt's error (`prompt ended error: 429 ...`) must be a 429. Only then can earlier assistant error messages for HTTP 429 from that same prompt contribute retry hints. Prompt text and tool output never contribute hints. A terminal failure other than 429, such as an unsupported API, follows ordinary failure handling.

For a failed print-mode review command, only an explicit HTTP 429 in the final diagnostic block of standard error counts. Retry header lines and a JSON response body may follow that status. A later plain-text failure or a structured error with another status or error type supersedes it. Explicit final or terminal error markers start a new diagnostic even on the same physical line; markers inside JSON response strings do not.

The evidence is an integer `retry-after-ms` or a `Retry-After` value, either integer seconds or an [HTTP-date](https://www.rfc-editor.org/rfc/rfc9110.html#section-5.6.7). All three HTTP-date formats are accepted: IMF-fixdate, RFC 850 and asctime; asctime's omitted timezone is UTC. The millisecond form is the provider's own, not an RFC fraction. The earliest finite deadline wins, both across hints in one diagnostic and across the current RPC prompt's 429 diagnostics, without an arbitrary duration cap. A negative or fractional delay, a malformed integer token, a nonfinite deadline or an unreadable date is not a hint. The terminal diagnostic stays in `error` with anything that looks like a credential masked.

An earlier retry can hit another 429. That costs one more short step and records another `rate_limited` event. The next wait again uses the earliest hint. `taskwatch/job_runner.py:_rate_limited` leaves the recovery count unchanged and refunds the uncompleted review reservation for that attempt.

With a deadline, the runner records `retry_not_before` (epoch seconds), keeps the saved stage and returns the review attempt it reserved, and only that attempt: an accepted verdict and the reservation of another attempt are never returned. The scanner confirms the service dead and frees its execution slot, so other jobs run, but a job in a shared target folder keeps its target and no other writer starts there. No scan or reboot launches the step before the deadline. At or after it, the next scan takes a free slot, applies the usual predecessor, approval, cancellation and target gates, and starts exactly one attempt of the saved stage, which clears the deadline. A zero or past deadline is due at the next scan or wake, never sooner; dates before the Unix epoch are stored as the already-due value `0.0`. The wait is not a decision for the owner, so `needs` does not list it, and it adds nothing to the stall time. `wait`, `approve` and `resume` keep a future deadline; only the due launch or `cancel`, which removes the retry for good, clears it. A `user_wait` that still has a deadline shows it in `needs`.

`needs` renders a deadline in UTC when it fits the calendar; a finite deadline outside that range is shown as epoch seconds instead.

Without a usable hint the job stops at `user_wait` with `wait_reason: rate_limit` and no counter used, because nothing guesses a delay. `resume` clears that stop, since it has no deadline.
