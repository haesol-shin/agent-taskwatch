## Job type: implement (review `code`)

An implement job builds the change in its own work folder and branch.

- Inputs: the intent, the spec with the template headings (only four with `spec_mode` `task_file`, see [Task-file mode](../spec-template.md#task-file-mode)), the `base`, and the result of any predecessor (for example a design), listed in the message.
- Result: committed work on the job's branch; the check accepts only a clean, committed tree. A declared publication unit covers the complete result and requires the three texts in [configuration](../configuration.md#public-text); [Checks](../checks.md#public-text-evidence) owns the evidence and copy contract.
- Check: the job's `check_command` (the repository's own tests run inside it), the required files, the checklist, the commit message rules, then the brief check.
- Review: the common rules, `code.md` and the `design_check` of the verdict line.
- Landing: disabled by default. Only caller-authorized `land: true` enters the deterministic publication, CI, merge, tree verification, post-merge CI and optional host install transaction after accepted review; [configuration](../configuration.md#automatic-landing) owns authority, pins, stops, restart and immutable predecessor rules. Preparing public text or receiving PASS does not grant publication authority.
- Self-check: before the step ends, check the texts against the rules that failed most often in review. K-15: compare the commit, title and body with `git diff <base> HEAD` and the log of the End check, and quote that log in Testing. K-10: grep the docs and tests for each name, key or phrase the change renamed, and fix every place that still describes the old behavior.
- Brief: `What changed and why` points into the diff. Name every choice you made that the spec did not settle in `Choices made`, with `who` set to `agent`.
