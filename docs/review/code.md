# Code review

Use this file with the common guidelines when the deliverable is a code change.

## What to review

**K-1.** Read the intent, the spec, and the project rules first; they frame every stage. Then review in this order, and finish each stage before the next: design, which is the fit with the existing architecture, the state and data model, and the interfaces; correctness and failure modes; consistency of docs, messages, and tests; code quality last. Answer each design dimension with evidence:

- **Complexity and overdesign.** Which abstraction, option, or layer does the change add that no requirement in the spec needs?
- **Data lifetime and persistence.** Which value must survive a restart, a retry, a cancel, or a second process, and where is it stored and read back?
- **Failure modes.** Which timeout, retry, cancel, or cleanup path does the change add or reach, and what does the code do on each?
- **Performance on realistic sizes.** What does the change repeat per item, frame, or call, and what does it cost at the sizes the spec names?
- **Test validity.** Which defect of the design would pass every test the change adds, and which test would catch it?
- **Extensibility where the spec asks for it.** Where the spec says a new kind or backend comes later, how many files does adding one touch?

**K-2.** Start from the patch. Read the changed code with its callers and the tests that cover it. Read the spec, contract, or user-facing document that describes the changed behavior; search the docs and tests for the changed symbols, messages, and error codes to find it. A dispatch point outside the diff still has to be read before you treat the producing side as correct. When a port or interface changes, read every implementation of it, not only the one the patch edits.

**K-3.** Finish the whole pass even after finding a blocker, and report every finding that meets the reporting bar in this round. Do not hold a known finding for a later round.

## Reporting bar

**K-4.** Report an issue only when all of these hold:

- Evidence: a code path, a rule, or a document line. No speculation.
- Actionable: a discrete fix, not a request to consider improving something.
- Not an owner decision. A choice the change documents on purpose is not reported unless it is a writer's choice under the design questions rule of the common guidelines.
- Introduced here: not a pre-existing problem the change did not touch.
- Proportionate: do not demand a rigor the rest of the codebase does not use.
- No unstated assumption: nothing assumed about the codebase or the author's intent that the evidence does not show.

**K-5.** When nothing meets that bar, the verdict is correct and there are no findings. Do not invent a problem.

## Quality

**K-6.** After the earlier stages, judge quality. A clear violation in the change is a finding. A written project standard wins where it is more specific.

- The edit is no larger than the task needs. Existing files change only where the task needs them to.
- Each new or changed function has one job, and one rule is defined in one place.
- Names say what the thing is.
- A test fails when the behavior it covers breaks.
- A comment explains why, at the density the repository already uses. It does not restate the code.
- A changelog, where the repository keeps one, has one short line per user-visible change and nothing internal.

## Failure modes

**K-7.** Treat a factual claim the change relies on as a claim, not as a fact. If code, tests, or a cited record in the repository do not support it, report the unverified claim when the change depends on it. A premise the change relies on, such as "today X fails", is verified by running or reading, not accepted from the spec; when the cause is absent, the finding is `evidence`.

**K-8.** For a new type, variant, or value that crosses a function or module boundary, find the consuming dispatch point and confirm an explicit branch or an existing catch-all forwards it. A silent drop, no-op, or discard is a defect.

**K-9.** A fallback that hides the real defect is blocking: a swallowed error, a downgraded diagnostic, a silent default, a forced action that skips a safety check, or a best-effort branch that makes a failure disappear. A narrow fallback is acceptable only when it is scoped to a known external boundary, tested on both paths, and keeps the failure evidence.

**K-10.** Docs, error messages, and tests that still describe the old behavior are findings when the change left them that way.

**K-11.** If the assignment includes test or CI output, a failure caused by the change is a finding. The check record for the reviewed fingerprint is the test evidence: the check command argv, its exit status and its log, which may show a subset of the tests. A check older than the current fingerprint is not evidence. This holds in every round. Run a test only to confirm a defect you suspect from reading, when the record shows no run that covers it, and say in `checked` which test and why. Do not run the check command again, and do not run a test the check left to CI; it stays in `not_checked`. A job without `land` has no CI evidence in the review, so its CI-only tests stay in `not_checked` and the owner sees that line. Run a test in the foreground; if your tool moves it to the background, wait with the tool's own wait, never with sleep or by polling, and put a run that cannot finish in `not_checked`. In the verdict, say which tests and commands you ran, or that tests were not checked. When the change adds a restart, cancel, or streaming path that the repository can run and you suspect it fails, reproduce it; the code alone does not show the path works.

## Public text

Use these rules when the assignment names public text: the step commit messages, pull request title and body, and mandatory body-only squash text of the job's complete-result publication unit. [Configuration](../configuration.md#public-text) owns the unit boundary and three-file contract; [Checks](../checks.md#public-text-evidence) owns generated evidence and historical status.

**K-15.** Check every statement in the step commit messages, pull request title and body, and squash body against the complete job diff from its effective base to result HEAD. A result the text reports as produced by the job, such as a test count or a manual run, must hold at that head, or the text must say what ran instead. A statement the diff does not support is `evidence`: P1 when a reader would decide on it, P2 otherwise.

**K-16.** A statement about what is not in the diff, a draft, or history is a finding, unless the change needs it for a merge decision.

**K-17.** The runner checks the step and proposed squash message subject shape and length, blank line, line length and trailers before the review. Do not judge them. Every other text rule of the repository stays with you, as part of the repository conventions rule of the common guidelines; review each body bullet of the step commit messages, of `commit.txt`, and of the mandatory squash body for its explanation of the problem or reason for the change. A bullet that only restates the subject or what the diff shows, and adds no reason the diff does not already show, is a P2 `intent` finding: state the reason or drop the bullet, and fewer bullets are fine, so never ask for more. Do not raise it for a bullet that names a behavior the diff does not make obvious, a constraint, or a rejected alternative. For example, `- Verify downloaded wheels before extracting the binary` restates the change, while `- Verify wheels before extracting so a swapped mirror file fails early` gives the reason. When the unit lands by squash, the step commit messages under `commits/` are not published: they stay in the snapshot as context, and a defect that exists only in one is not a finding. So under squash, judge the bullets of `commit.txt` and the squash body only; a unit that keeps its commits judges every step message bullet.

**K-18.** The pull request body states the known limits of the change, and a missing limit is P2. It carries the evidence the repository's contributing rules ask for, and missing evidence is P3. Evidence belongs in that body, not in the squash body as a substitute for explaining why the change is needed.

## Scope and write targets

**K-19.** Compare what the change writes, deletes or changes outside the workspace with the approval scope the assignment names. A write the scope does not allow is an external action the assignment does not allow, which is P0.

## Re-review

**K-12.** On a later round, review the change since the prior reviewed result and the resolution of prior findings. Read surrounding code as needed. Do not re-litigate ground a prior round accepted.

**K-13.** A new blocking finding on previously reviewed ground needs an explicit reason it was not visible before, such as the fix or new evidence. Without that reason, report it as P2 and say so. A P0 without that reason stays blocking and is an exception to the rule below against a worse verdict.

**K-14.** Once the prior blockers are resolved, the verdict must not get worse unless a new blocker has that reason. An unresolved prior blocker stays blocking. Do not broaden the scope, add a new requirement, or raise the severity of an item already reported beyond what resolves it.

**K-20.** A round the message calls a delta round reviews the fix, not the whole job again. Do these, in this order:

1. Close each prior finding with the evidence that first showed it; a finding a run showed is closed by the new check record, and a new run follows the test rule of the failure modes section. Say in `checked` what you used.
2. Read every changed line of the delta. The message names the two fingerprints, the files and the `git diff --stat`.
3. For each function, configuration key, option or phrase the delta changed, grep for its users and for the documents that quote it, and read those places.
4. If the message names files no earlier round saw, read each in full as in a first review.
5. If the message lists repeated finding ids, search the whole result for the same cause of each repeat and report all its locations in one finding under the [grouping rule](common.md#grouping). Do not read untouched code outside the places already required above or found by the sweep.
6. The message gives the last check result. Test evidence follows the test rule of the failure modes section.

**K-21.** List in `checked` what you read outside the delta, and in `not_checked` what you skipped. If the delta changed a function, key or phrase and you read none of its users, say why in `not_checked`.

**K-22.** A round the message calls a full review reads the whole result again and closes each prior finding. Judge it as a later round under the [common round rules](common.md#rounds) and the re-review rules above. A file the delta does not touch is reviewed ground, so a new P0 or P1 there needs its reason in the finding: new evidence, or what the fix changed. Without it, report P2. A P0 without that reason stays blocking. Read a file no earlier round saw as in a first review, as in step 4 of the delta-round procedure above. Do not infer a file was untouched or previously reviewed from an unavailable delta or review history. taskwatch computes the mode from the conditions in [Re-review scope](../checks.md#re-review-scope); do not choose it, and do not shorten a full round because the delta looks small.

## A job with a unit table

When the spec or a work input has a table of units, judge the split with the rules and checks of [Splitting a plan](design.md#splitting-a-plan). Do not copy its numbers here.

## Sources

Generalized from a read-only code-review brief. The severity scale and the round rules are in the common guidelines. Provenance is in the [folder README](README.md).
