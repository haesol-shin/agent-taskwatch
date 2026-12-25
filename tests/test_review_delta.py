"""Round 2 and later of a code review: the delta, and the conditions of a full review."""

import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from taskwatch import review_delta
from taskwatch.job_cli import main
from tests.git_fixture import add_submodule_with_program, git, make_repo
from tests.test_public_text import UnitEnv
from tests.verdicts import CODE_PASS

REPLY = {"reply": f"{CODE_PASS}\nNo findings."}


def commit(repo: Path, files: dict[str, str], message: str = "work") -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        git(repo, "add", name)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def lines(n: int, tag: str = "a") -> str:
    return "".join(f"{tag}{i}\n" for i in range(n))


def review(fingerprint: str, base: str, *findings: dict, round: int = 1) -> dict:
    return {"fingerprint": fingerprint, "base": base, "round": round, "findings": list(findings)}


def finding(rule: str = "K-4", severity: str = "P1", location: str = "a.py:1") -> dict:
    return {"finding": "F1", "severity": severity, "rule": rule, "location": location}


class Round:
    """A repo with a first reviewed commit of 20 lines and a fix on top."""

    def __init__(self, tmp_path: Path, name: str = "repo") -> None:
        self.repo = make_repo(tmp_path, name)
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.first = commit(self.repo, {"a.py": lines(20)}, "feat: first")

    def decide(self, fix: dict[str, str], *, scope: str = "", prior=None, base=None):
        head = commit(self.repo, fix, "fix: second")
        return review_delta.decide(
            self.repo,
            os.environ,
            base=self.base if base is None else base,
            fingerprint=head,
            approval_scope=scope,
            prior=prior or [review(self.first, self.base)],
        )


@pytest.fixture
def rnd(tmp_path):
    return Round(tmp_path)


def other(rnd: Round, name: str) -> Round:
    """A second repo for a second case in the same test: a delta runs from the first commit."""
    return Round(rnd.repo.parent, name)


def test_a_small_fix_in_a_reviewed_file_is_a_delta_round(rnd):
    scope = rnd.decide({"a.py": lines(20).replace("a3", "fixed")})
    assert (scope.mode, scope.reasons, scope.new_files) == ("delta", (), ())
    assert (scope.lines, scope.first_lines, scope.ratio) == (2, 20, 0.1)
    assert scope.files == ("a.py",) and "a.py" in scope.stat


def test_f1_a_file_no_earlier_round_saw_is_read_in_full_and_the_round_stays_a_delta(rnd):
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x"), "b.py": "one\n"})
    assert scope.mode == "delta" and scope.new_files == ("b.py",)
    assert scope.reasons[0].startswith("F1:") and "b.py" in scope.reasons[0]
    text = "\n".join(review_delta.message_lines(scope, 2, []))
    assert "Read each in full" in text and "b.py" in text and "full review" not in text


def test_f1_does_not_fire_again_for_a_file_a_later_round_already_read(rnd):
    second = commit(rnd.repo, {"b.py": "one\n"}, "fix: add b")
    prior = [review(rnd.first, rnd.base), review(second, rnd.base)]
    scope = rnd.decide({"b.py": "two\n"}, prior=prior)
    assert scope.mode == "delta" and scope.new_files == ()


def test_f2_a_delta_over_half_of_the_first_diff_is_a_full_review(rnd):
    scope = rnd.decide({"a.py": lines(20, "z")})  # 40 changed lines against 20
    assert scope.mode == "full" and scope.reasons[0].startswith("F2:") and scope.ratio == 2.0
    text = "\n".join(review_delta.message_lines(scope, 2, []))
    assert "a full review" in text and "F2:" in text


def test_f2_a_small_delta_stays_a_delta_and_a_rewrite_does_not(rnd):
    scope = rnd.decide({"a.py": lines(20).replace("a1\n", "m\n").replace("a2\n", "n\n")})
    assert (scope.lines, scope.ratio, scope.mode) == (4, 0.2, "delta")
    exact = other(rnd, "exact").decide({"a.py": lines(20, "k")[: -len("k19\n")] + "a19\n"})
    assert exact.lines > 10  # all but one line changed: well over half
    assert exact.mode == "full"


def test_f2_400_lines_is_a_full_review_even_when_it_is_under_half(tmp_path):
    repo = make_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    first = commit(repo, {"big.py": lines(2000)}, "feat: big")
    head = commit(repo, {"big.py": lines(2000).replace("a", "b", 201)}, "fix: many")
    scope = review_delta.decide(
        repo,
        os.environ,
        base=base,
        fingerprint=head,
        approval_scope="",
        prior=[review(first, base)],
    )
    assert scope.lines > 400 and scope.ratio is not None and scope.ratio < 0.5
    assert scope.mode == "full" and scope.reasons[0].startswith("F2:")


def test_f3_a_base_that_differs_from_the_last_reviews_is_a_full_review(rnd):
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x")}, base="b" * 40)
    assert scope.mode == "full" and scope.reasons[0].startswith("F3:")
    old = rnd.decide(
        {"a.py": lines(20).replace("a4", "x")}, prior=[{**review(rnd.first, ""), "base": None}]
    )
    assert old.mode == "full"  # a record from before the field exists counts as different


@pytest.mark.parametrize(("last_severity", "mode"), [("P0", "full"), ("P1", "delta")])
def test_f5_only_a_p0_in_the_last_review_forces_a_full_review(rnd, last_severity, mode):
    second = commit(rnd.repo, {"a.py": lines(20).replace("a2", "fixed")})
    prior = [
        review(rnd.first, rnd.base, finding(severity="P0")),
        review(second, rnd.base, finding(severity=last_severity), round=2),
    ]
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x")}, prior=prior)
    assert scope.mode == mode
    assert any(r.startswith("F5:") for r in scope.reasons) == (mode == "full")


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml", "deploy/.env.prod", "keys/server.pem", "app/auth/login.py"]
)
def test_f6_a_security_path_in_the_delta_is_a_full_review(rnd, path):
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x"), path: "x\n"})
    assert scope.mode == "full" and any(r.startswith("F6:") and path in r for r in scope.reasons)


def test_f6_a_path_the_approval_scope_names_is_a_full_review(rnd):
    fix = {"a.py": lines(20).replace("a3", "x"), "docs/guide/x.md": "x\n"}
    assert rnd.decide(fix, scope="Write only in docs/guide/").mode == "full"
    elsewhere = {"a.py": lines(20).replace("a4", "x"), "docs/other/x.md": "x\n"}
    assert other(rnd, "elsewhere").decide(elsewhere, scope="Write only in docs/guide/").mode == (
        "delta"
    )


@pytest.mark.parametrize(("severity", "mode"), [("P1", "delta"), ("P0", "full")])
def test_f7_adds_a_sweep_without_changing_the_mode(rnd, severity, mode):
    repeat = {
        **finding("K-8", severity=severity, location="a.py:9"),
        "repeat_of": "r1.F1",
        "repeat_reason": "the same defect",
    }
    again = [
        review(rnd.first, rnd.base, finding("K-7", location="a.py:1")),
        review(rnd.first, rnd.base, repeat, round=2),
    ]
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x")}, prior=again)
    assert scope.mode == mode
    assert scope.record()["sweep"] == ["r2.F1"]
    text = "\n".join(review_delta.message_lines(scope, 3, []))
    assert "Same-cause sweep for repeated findings: r2.F1." in text
    assert "Search the whole result for the same cause" in text
    assert "report every location in one finding per cause" in text
    assert "A P0 stays blocking even without a reason it was not visible before." in text
    assert "This overrides any copied guideline that would report it as P2." in text


def test_f7_a_shared_rule_without_repeat_of_is_not_a_repeat(rnd):
    again = [
        review(rnd.first, rnd.base, finding("K-7", location="a.py:1")),
        review(rnd.first, rnd.base, finding("K-7", location="a.py:9"), round=2),
    ]
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x")}, prior=again)
    assert scope.mode == "delta" and scope.sweep == ()
    assert "Same-cause sweep" not in "\n".join(review_delta.message_lines(scope, 3, []))


def test_a_diff_that_cannot_be_read_is_a_full_review(rnd):
    prior = [review("0" * 40, rnd.base)]
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x")}, prior=prior)
    assert scope.mode == "full" and scope.lines is None and "cannot be read" in scope.reasons[-1]
    message = "\n".join(review_delta.message_lines(scope, 2, []))
    assert "Delta since" not in message
    assert "Do not treat the missing delta file list as proof" in message


def test_full_round_keeps_the_latest_delta_when_earlier_history_is_unreadable(rnd):
    prior = [review("0" * 40, rnd.base), review(rnd.first, rnd.base, round=2)]
    scope = rnd.decide({"added.py": "new\n"}, prior=prior)
    assert scope.mode == "full"
    assert "added.py" in scope.stat
    message = "\n".join(review_delta.message_lines(scope, 3, []))
    assert "Delta since the last review: 1 lines in 1 files." in message
    assert "Files the delta touches: added.py" in message
    assert "Earlier review history cannot be read" in message
    assert "No earlier round saw these files" not in message


def test_new_findings_counts_rule_and_location_pairs_no_round_reported():
    prior = [review("x", "b", finding("K-1", location="a:1"), finding("K-2", location="b:2"))]
    now = [finding("K-1", location="a:1"), finding("K-1", location="a:5"), finding("K-3")]
    assert review_delta.new_findings(prior, now) == 2
    assert review_delta.new_findings([], now) == 3


# --- through the runner ------------------------------------------------------------------


@pytest.fixture
def unit_env(tmp_path, monkeypatch):
    env = UnitEnv(tmp_path, monkeypatch)
    main(["--root", str(tmp_path / "root"), "init"])
    return env


def first_round(env: UnitEnv) -> None:
    env.scenario([REPLY, REPLY])
    commit(env.tree, {"big.txt": lines(20), "out.txt": "ok\n"}, "feat(x): add\n\nWhy.")
    assert env.problems() == []
    assert env.run("review") == 0


def second_round(env: UnitEnv, files: dict[str, str]) -> str:
    commit(env.tree, files, "fix(x): more\n\nA reason.")
    assert env.run("review") == 0  # the result changed: back to the check
    assert env.problems() == []
    assert env.run("review") == 0
    return env.prompts()[-1]


def test_the_second_round_message_holds_the_delta_the_check_and_the_ratio(unit_env):
    first_round(unit_env)
    old = unit_env.get().reviews[-1]["fingerprint"]
    prompt = second_round(unit_env, {"big.txt": lines(20).replace("a3", "fixed")})
    assert "Review the fix, not the whole job again" in prompt
    assert f"Previously reviewed fingerprint: {old}" in prompt
    assert (
        "Delta since the last review: 2 lines in 1 files (9% of the first review's diff)" in prompt
    )
    assert "Files the delta touches: big.txt" in prompt
    assert "git diff --stat of the delta:" in prompt and "big.txt | 2 +-" in prompt
    assert "Last check: passed, exit code 0, log " in prompt
    assert "test evidence (K-11)" in prompt and "Do not run again" not in prompt
    assert "Findings of the last review:" in prompt and "No findings." in prompt
    assert "a full review" not in prompt


def test_the_round_record_keeps_minutes_new_findings_and_the_ratio(unit_env):
    first_round(unit_env)
    second_round(unit_env, {"big.txt": lines(20).replace("a3", "fixed")})
    one, two = unit_env.get().reviews
    base = unit_env.get().base
    assert (one["base"], one["delta_ratio"], "rereview" not in one) == (base, None, True)
    assert (two["base"], two["delta_ratio"], two["new_findings"]) == (base, 0.09, 0)
    assert isinstance(two["minutes"], float) and two["minutes"] >= 0
    assert two["rereview"] == {
        "mode": "delta",
        "reasons": (),
        "new_files": (),
        "files": ("big.txt",),
        "lines": 2,
        "first_lines": 22,
        "ratio": 0.09,
        "sweep": (),
    }


def test_rereview_uses_a_prior_record_without_sweep(unit_env):
    first_round(unit_env)
    second_round(unit_env, {"big.txt": lines(20).replace("a3", "fixed")})
    prior = unit_env.get().to_json()["reviews"]
    del prior[-1]["rereview"]["sweep"]
    unit_env.put("deliver_pending", reviews=tuple(prior))
    unit_env.scenario([REPLY])
    prompt = second_round(unit_env, {"big.txt": lines(20).replace("a3", "updated")})
    assert "Review the fix, not the whole job again" in prompt
    assert f"Previously reviewed fingerprint: {prior[-1]['fingerprint']}" in prompt
    assert "re-review round 3" in prompt
    assert unit_env.get().stage == "deliver_pending"


def test_a_security_path_in_the_delta_sends_a_full_review(unit_env):
    first_round(unit_env)
    prompt = second_round(unit_env, {".github/workflows/ci.yml": "on: push\n"})
    assert "and a full review" in prompt and "F6:" in prompt
    assert "Review the fix, not the whole job again" not in prompt
    assert "Read all of it and judge it as a later round" in prompt
    assert "Without that reason report P1 findings as P2." in prompt
    assert "A P0 stays blocking even without a reason it was not visible before." in prompt
    assert "Delta since the last review: 1 lines in 1 files" in prompt
    assert "Files the delta touches: .github/workflows/ci.yml" in prompt
    assert (
        "No earlier round saw these files. Read each in full, as in a first review: "
        ".github/workflows/ci.yml" in prompt
    )
    assert unit_env.get().reviews[-1]["rereview"]["mode"] == "full"


def test_a_rebase_onto_newer_work_changes_the_effective_base_and_is_f3(tmp_path):
    repo = make_repo(tmp_path, "rebased")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "work")
    first = commit(repo, {"a.py": lines(20)}, "feat: first")
    assert review_delta.effective_base(repo, os.environ, first, "work", base) == base
    git(repo, "checkout", "-q", "main")
    upstream = commit(repo, {"other.py": "x\n"}, "feat: upstream")
    git(repo, "checkout", "-q", "work")
    git(repo, "rebase", "-q", "main")
    head = commit(repo, {"a.py": lines(20).replace("a3", "x")}, "fix: small")
    now = review_delta.effective_base(repo, os.environ, head, "work", base)
    assert now == upstream
    scope = review_delta.decide(
        repo,
        os.environ,
        base=now,
        fingerprint=head,
        approval_scope="",
        prior=[review(first, base)],
    )
    assert scope.mode == "full" and any(r.startswith("F3:") for r in scope.reasons)


def test_a_branch_without_its_own_commit_keeps_the_recorded_base(rnd):
    head = git(rnd.repo, "rev-parse", "HEAD")
    assert review_delta.effective_base(rnd.repo, os.environ, head, "", rnd.base) == rnd.base


@pytest.mark.parametrize("path", ["credentials.json", "config/secret_key.txt", "secrets.yml"])
def test_f6_a_secret_or_credential_prefix_is_a_security_path(rnd, path):
    scope = rnd.decide({"a.py": lines(20).replace("a3", "x"), path: "x\n"})
    assert scope.mode == "full" and any(r.startswith("F6:") for r in scope.reasons)


def test_f6_an_absolute_path_in_the_approval_scope_is_read_under_the_work_folder(rnd):
    fix = {"a.py": lines(20).replace("a3", "x")}
    text = f"Write only {rnd.repo}/a.py and nothing else"
    scope = review_delta.decide(
        rnd.repo,
        os.environ,
        base=rnd.base,
        fingerprint=commit(rnd.repo, fix, "fix: x"),
        approval_scope=text,
        prior=[review(rnd.first, rnd.base)],
        roots=(str(rnd.repo),),
    )
    assert scope.mode == "full" and any(r.startswith("F6:") for r in scope.reasons)


@pytest.mark.parametrize("named", ["{root}/src", "{root}/src/", "{root}", "{root}/"])
@pytest.mark.parametrize("where", ["work", "target"])
def test_f6_a_directory_or_the_root_in_the_approval_scope_is_full(tmp_path, named, where):
    rnd = Round(tmp_path)
    other_root = tmp_path / "elsewhere"
    root = rnd.repo if where == "work" else other_root
    roots = (str(rnd.repo), str(other_root))
    scope_text = "Write only in " + named.format(root=root)
    fix = {"src/a.py": lines(20).replace("a3", "x")}
    head = commit(rnd.repo, fix, "fix: x")
    scope = review_delta.decide(
        rnd.repo,
        os.environ,
        base=rnd.base,
        fingerprint=head,
        approval_scope=scope_text,
        prior=[review(rnd.first, rnd.base)],
        roots=roots,
    )
    assert scope.mode == "full" and any(r.startswith("F6:") for r in scope.reasons)


def test_f6_a_bare_word_outside_a_root_is_not_a_path(rnd):
    fix = {"src/a.py": lines(20).replace("a3", "x")}
    head = commit(rnd.repo, fix, "fix: x")
    scope = review_delta.decide(
        rnd.repo,
        os.environ,
        base=rnd.base,
        fingerprint=head,
        approval_scope="Edit src only if needed",
        prior=[review(rnd.first, rnd.base)],
        roots=(str(rnd.repo),),
    )
    assert not any(r.startswith("F6:") for r in scope.reasons)


def conflict_merge(rnd: Round) -> tuple[str, str]:
    """Main moves with a conflicting a.py and a large new file; the fix merges it, keeping ours."""
    git(rnd.repo, "checkout", "-q", "-b", "moved", rnd.base)
    moved = commit(rnd.repo, {"a.py": "other\n", "big.txt": lines(500)}, "feat: main moves")
    git(rnd.repo, "checkout", "-q", "main")
    git(rnd.repo, "merge", "-q", "--no-edit", "-X", "ours", moved)
    return moved, git(rnd.repo, "rev-parse", "HEAD")


def test_a_merge_of_the_conflicting_main_reads_only_how_the_conflict_was_resolved(rnd):
    moved, head = conflict_merge(rnd)
    prior = [review(rnd.first, rnd.base)]
    kwargs = {"fingerprint": head, "approval_scope": "", "prior": prior}
    scope = review_delta.decide(rnd.repo, os.environ, base=moved, conflict_base=moved, **kwargs)
    assert (scope.mode, scope.reasons, scope.remerge) == ("delta", (), head)
    assert scope.files == ("a.py",) and "big.txt" not in scope.stat
    text = "\n".join(review_delta.message_lines(scope, 2, []))
    assert f"git show --remerge-diff {head}" in text and scope.record()["remerge"] == head
    # The same result without the named conflict is today's rule: a moved base reads everything.
    plain = review_delta.decide(rnd.repo, os.environ, base=moved, **kwargs)
    assert plain.mode == "full" and plain.remerge == ""
    assert any(reason.startswith("F3:") for reason in plain.reasons)


def test_commits_after_the_conflict_merge_join_its_resolution(rnd):
    moved, merged = conflict_merge(rnd)
    head = commit(rnd.repo, {"c.py": "late\n"}, "fix: after the merge")
    scope = review_delta.decide(
        rnd.repo,
        os.environ,
        base=moved,
        fingerprint=head,
        approval_scope="",
        prior=[review(rnd.first, rnd.base)],
        conflict_base=moved,
    )
    assert (scope.mode, scope.remerge, scope.files) == ("delta", merged, ("a.py", "c.py"))
    assert scope.new_files == ("c.py",)


def test_a_rebase_instead_of_the_merge_keeps_the_full_review(rnd):
    moved, _ = conflict_merge(rnd)
    git(rnd.repo, "reset", "-q", "--hard", rnd.first)
    head = commit(rnd.repo, {"a.py": lines(20).replace("a3", "x")}, "fix: not a merge")
    scope = review_delta.decide(
        rnd.repo,
        os.environ,
        base=moved,
        fingerprint=head,
        approval_scope="",
        prior=[review(rnd.first, rnd.base)],
        conflict_base=moved,
    )
    assert scope.mode == "full" and scope.remerge == ""


# --- short review: the diff classes that cannot alter behavior ---------------------------


def short(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> tuple[str, ...]:
    repo = make_repo(tmp_path, f"short{sum(1 for _ in tmp_path.iterdir())}")
    commit(repo, before, "feat: before")
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, after, "fix: after")
    return review_delta.short_review(repo, os.environ, base, head)


PACKAGE = '{\n  "name": "x",\n  "version": "1.2.3",\n  "dependencies": {"left": "^4.5.6"}\n}\n'


def test_a_lock_file_alone_is_a_short_review(tmp_path):
    assert short(
        tmp_path, {"uv.lock": "a 1.0.0\n"}, {"uv.lock": "a 1.0.1\n", "sub/Cargo.lock": "x\n"}
    ) == (
        "sub/Cargo.lock: lock file",
        "uv.lock: lock file",
    )


@pytest.mark.parametrize("name", ["a.py", "run.sh", "app.ts", "app.js", "Makefile", "notes.txt"])
def test_any_other_file_beside_a_lock_file_is_a_full_review(tmp_path, name):
    assert short(tmp_path, {"uv.lock": "a\n"}, {"uv.lock": "b\n", name: "x = 1\n"}) == ()


def test_a_manifest_that_changes_only_version_strings_is_short(tmp_path):
    after = PACKAGE.replace("1.2.3", "1.2.4").replace("^4.5.6", "^4.6.0")
    classes = short(tmp_path, {"package.json": PACKAGE}, {"package.json": after})
    assert classes == ("package.json: manifest, version strings only",)


@pytest.mark.parametrize(
    "after",
    [
        PACKAGE.replace('"left"', '"right"'),  # another package, same version
        PACKAGE.replace("}\n}", '},\n  "scripts": {"x": "node a.js"}\n}'),  # added line
        PACKAGE.replace("^4.5.6", "latest"),  # a version string became a word
    ],
)
def test_a_manifest_change_beyond_version_strings_is_a_full_review(tmp_path, after):
    assert short(tmp_path, {"package.json": PACKAGE}, {"package.json": after}) == ()


def test_markdown_wording_up_to_three_words_per_line_is_short(tmp_path):
    before = {"docs/a.md": "One two three four five.\nUnchanged line here.\n"}
    after = {"docs/a.md": "One 2 3 four five.\nUnchanged line here.\n"}
    assert short(tmp_path, before, after) == ("docs/a.md: Markdown, at most 3 words per line",)


def test_markdown_that_rewrites_more_than_three_words_in_a_line_is_a_full_review(tmp_path):
    before = {"a.md": "One two three four five.\n"}
    assert short(tmp_path, before, {"a.md": "One 2 3 4 5.\n"}) == ()


def test_a_new_markdown_file_or_a_security_path_is_a_full_review(tmp_path):
    assert short(tmp_path, {"a.md": "x\n"}, {"b.md": "x\n"}) == ()
    assert short(tmp_path, {"uv.lock": "a\n"}, {"uv.lock": "b\n", ".github/x.md": "x\n"}) == ()


def test_an_empty_diff_is_no_short_review(tmp_path):
    repo = make_repo(tmp_path, "empty")
    head = git(repo, "rev-parse", "HEAD")
    assert review_delta.short_review(repo, os.environ, head, head) == ()


@pytest.fixture
def short_env(unit_env):
    git(
        Path(unit_env.get().target),
        "remote",
        "add",
        "origin",
        "https://github.com/sample/project.git",
    )
    # The job's own check wants an out.txt this diff must not contain.
    unit_env.put("check", check_command=(sys.executable, "-c", "pass"))
    return unit_env


def enable(env: UnitEnv, value: bool = True) -> None:
    env.config = replace(env.config, short_review={"github.com/sample/project": value})


def review_prompt(env: UnitEnv, files: dict[str, str]) -> str:
    env.scenario([REPLY])
    commit(env.tree, files, "feat(x): add\n\nWhy.")
    assert env.problems() == []
    assert env.run("review") == 0
    return env.prompts()[-1]


def test_a_lock_only_result_gets_a_short_round_when_the_host_opts_in(short_env):
    enable(short_env)
    prompt = review_prompt(short_env, {"uv.lock": "a 1.0.0\n"})
    assert "This is a short review." in prompt and "- uv.lock: lock file" in prompt
    assert f"git diff {short_env.get().base} {short_env.get().fingerprint}" in prompt
    assert short_env.get().reviews[-1]["short_review"] == ("uv.lock: lock file",)


def test_a_short_round_with_public_text_still_checks_that_text(short_env):
    enable(short_env)
    prompt = review_prompt(short_env, {"uv.lock": "a 1.0.0\n"})
    assert "every statement in the public text snapshot" in prompt


def test_a_short_round_without_public_text_has_no_such_item():
    lines = review_delta.short_lines("b", "f", ["uv.lock: lock file"])
    assert "public text" not in "\n".join(lines)


@pytest.mark.parametrize("files", [{"a.py": "x = 1\n"}, {"uv.lock": "a\n", "run.sh": "ls\n"}])
def test_a_script_hunk_keeps_the_full_review(short_env, files):
    enable(short_env)
    prompt = review_prompt(short_env, files)
    assert "short review" not in prompt
    assert "short_review" not in short_env.get().reviews[-1]


@pytest.mark.parametrize("value", [None, False])
def test_a_host_without_the_key_or_with_false_keeps_the_full_review(short_env, value):
    if value is not None:
        enable(short_env, value)
    prompt = review_prompt(short_env, {"uv.lock": "a 1.0.0\n"})
    assert "short review" not in prompt
    assert "short_review" not in short_env.get().reviews[-1]


def test_the_round_after_a_short_review_reads_the_whole_result(short_env):
    enable(short_env)
    review_prompt(short_env, {"uv.lock": "a 1.0.0\n"})
    prior = short_env.get().to_json()["reviews"]
    short_env.put("deliver_pending", reviews=tuple(prior))
    short_env.scenario([REPLY])
    prompt = second_round(short_env, {"uv.lock": "a 1.0.1\n"})
    assert "and a full review" in prompt and "S1:" in prompt
    assert short_env.get().reviews[-1]["rereview"]["mode"] == "full"


def test_changed_lines_run_no_program_of_a_submodule(tmp_path):
    repo = make_repo(tmp_path)
    marker = tmp_path / "marker"
    sub = add_submodule_with_program(repo, marker, "diff.external")
    git(repo, "config", "diff.submodule", "diff")
    git(sub, "commit", "-am", "change")
    git(repo, "commit", "-am", "move sub")
    ((removed, added),) = review_delta._changed_lines(repo, os.environ, "HEAD^", "HEAD", "sub")
    assert not marker.exists()
    assert removed[0].startswith("Subproject commit") and added[0].startswith("Subproject commit")
