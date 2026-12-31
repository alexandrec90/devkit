"""`scripts/fix_plan.py`: the decision behind the one-question fix task.

Every function is pure over the shapes `gh` returns, so nothing here touches a network
or a subprocess. The plan's four rules -- one PR gets one session, a vendored failure
shared across consumers goes to devkit once, a release PR and a superseded adoption get
nothing -- each have the case that motivated them, and the ledger has the second click.
"""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path
from typing import Any

import pytest
from support import load_script

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import e2e_results as fix_plan_e2e
import fix_ledger
import fix_plan

PREFIXES = ("agent/auto/devkit-upgrade-", "agent/devkit-upgrade-")
VENDORED_SIG = (
    "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
)
NOW = _dt.datetime(2026, 9, 18, 12, 0, tzinfo=_dt.UTC)

SUMMARY = """\
=========================== short test summary info ============================
FAILED scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test - AssertionError: write a test naming these
FAILED tests/test_x.py::test_y - assert 1 == 2
FAILED tests/test_x.py::test_y - assert 1 == 2
"""

LINT = """\
scripts/lint-all.py:12:1: F401 `os` imported but unused
scripts/other.py:40: error: Incompatible return value type
"""


def failure(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.PR,
        "project": "carameli",
        "number": 412,
        "title": "Adopt devkit v0.11.21 (10 vendored file(s))",
        "url": "https://github.com/x/carameli/pull/412",
        "head": "agent/auto/devkit-upgrade-v0-11-21-0917",
        "base": "main",
        "sha": "abc123",
        "reason": "1 check failing",
        "signature": (
            "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
        ),
    }
    base.update(fields)
    return fix_plan.Failure(**base)


# --- the signature ------------------------------------------------------------------


# --- the direct flow ----------------------------------------------------------------

RED_BASE = {"kind": fix_plan.BRANCH, "number": 0, "head": "", "workflow": "PR Gate"}
PRE_COMMIT_JOB = "Pre-commit gate"
PRE_COMMIT_STEP = f"{PRE_COMMIT_JOB} / Run every hook over the whole repo"


def moves(*direct: str, red: list) -> list[str]:
    """What the plan does with `red`, with `direct` named as the direct-flow projects."""
    return [decision.action for decision in fix_plan.plan(red, "", PREFIXES, direct)]


def test_a_red_base_holds_no_conflict_resolver_in_the_direct_flow():
    """Nothing waits on the base being green, and a conflicted PR is the one thing the
    drain skips."""
    red = [
        failure(project="roguelike", signature=("tests/test_a.py::t",), **RED_BASE),
        failure(project="roguelike", number=2, head="agent/b", signature=(fix_plan.CONFLICT,)),
    ]
    assert fix_plan.RESOLVE in moves("roguelike", red=red)
    assert fix_plan.RESOLVE not in moves(red=red)


def test_a_direct_flow_pr_red_on_its_own_stays_held_by_a_red_base():
    """Only the conflict is special: a failing PR against a red base inherits its red."""
    red = [
        failure(project="roguelike", signature=("tests/test_a.py::t",), **RED_BASE),
        failure(project="roguelike", number=2, head="agent/b", signature=("tests/test_b.py::t",)),
    ]
    assert fix_plan.HOLD in moves("roguelike", red=red)


def test_another_projects_flow_changes_nothing_here():
    red = [
        failure(project="carameli", signature=("tests/test_a.py::t",), **RED_BASE),
        failure(project="carameli", number=2, head="agent/b", signature=(fix_plan.CONFLICT,)),
    ]
    assert fix_plan.RESOLVE not in moves("roguelike", red=red)


@pytest.mark.parametrize(
    ("sig", "hooks"),
    [
        (("Lint + hook-script tests / Format",), ()),
        ((fix_plan.MIRROR_TEST,), ()),
        ((fix_plan.MIRROR_TEST, "Lint + hook-script tests / Format"), ()),
        ((PRE_COMMIT_STEP,), ((PRE_COMMIT_JOB, "ruff-format"),)),
        (
            (PRE_COMMIT_STEP, "Lint / Lint"),
            ((PRE_COMMIT_JOB, "end-of-file-fixer"), ("Lint", "ruff-format")),
        ),
        (
            (PRE_COMMIT_STEP,),
            ((PRE_COMMIT_JOB, "codex-skill-mirror"), (PRE_COMMIT_JOB, "trailing-whitespace")),
        ),
    ],
)
def test_formatting_and_the_codex_mirror_are_tidys(sig, hooks):
    assert fix_plan.is_tidy_owned(sig, hooks)


@pytest.mark.parametrize(
    ("sig", "hooks"),
    [
        ((), ()),
        (("tests/test_a.py::t",), ()),
        ((fix_plan.MIRROR_TEST, "tests/test_a.py::t"), ()),
        (("lint scripts/a.py",), ()),
        ((PRE_COMMIT_STEP,), ()),  # a log that names no hook says nothing either way
        ((PRE_COMMIT_STEP,), ((PRE_COMMIT_JOB, "ruff-format"), (PRE_COMMIT_JOB, "detect-secrets"))),
        (("Tests / Application suite",), (("Tests", "ruff-format"),)),
        ((f"{fix_plan.MIRROR_TEST.split('::')[0]}::test_mirror_tree_removes_x",), ()),
    ],
)
def test_anything_else_is_not(sig, hooks):
    assert not fix_plan.is_tidy_owned(sig, hooks)


def test_a_hook_named_by_one_job_excuses_no_other():
    """D6: `Lint / Lint` red for its own reason, beside a formatting hook in the pre-commit
    job, was read as tidy's."""
    sig = (PRE_COMMIT_STEP, "Lint / Lint")
    assert not fix_plan.is_tidy_owned(sig, ((PRE_COMMIT_JOB, "ruff-format"),))


def test_the_hooks_a_failed_log_names_are_read_past_a_job_logs_prefix():
    prefix = "Pre-commit gate\tRun every hook\t2026-11-06T09:00:00.0000000Z "
    log = (
        f"{prefix}ruff format.....Failed\n{prefix}- hook id: ruff-format\n"
        f"{prefix}- files were modified by this hook\n"
        f"{prefix}\x1b[1m- hook id: detect-secrets\x1b[0m\n"
    )
    assert fix_plan.failed_hooks([log]) == (
        ("Pre-commit gate", "detect-secrets"),
        ("Pre-commit gate", "ruff-format"),
    )
    assert fix_plan.failed_hooks(["FAILED tests/a.py::t\n"]) == ()


def test_a_hook_with_no_log_prefix_belongs_to_no_job_unless_lint_all_wrote_it():
    """`lint-all.py` keeps the terminal to a status line, so a generated gate's `Would
    reformat` is in its artifact, whose header says whose it is."""
    assert fix_plan.failed_hooks(["Would reformat: a.py\n"]) == (("", "ruff-format"),)
    lint = f"{fix_plan.LINT_ARTIFACT}\n# ruff\nWould reformat: a.py\n"
    assert fix_plan.failed_hooks([lint]) == (("Lint", "ruff-format"),)
    assert fix_plan.is_tidy_owned(("Lint / Lint",), fix_plan.failed_hooks([lint]))


def test_a_default_branch_only_tidy_owes_sends_no_fixer_and_holds_no_pr():
    """Tidy runs on every merge; a fixer would race it, and a PR held behind this base
    would wait on no one."""
    red = [
        failure(
            project="roguelike",
            signature=(PRE_COMMIT_STEP,),
            hooks=((PRE_COMMIT_JOB, "ruff-format"),),
            **RED_BASE,
        ),
        failure(project="roguelike", number=2, head="agent/b", signature=("tests/test_b.py::t",)),
    ]
    assert moves("roguelike", red=red) == [fix_plan.SKIP, fix_plan.DISPATCH]


def test_a_tidy_red_past_its_grace_gets_a_fixer_and_holds_prs_like_any_other():
    """D5: `.github/workflows` whitespace is one input tidy can never land, so the skip
    cannot be forever."""
    assert fix_plan.TIDY_GRACE == _dt.timedelta(hours=1)
    red = [
        failure(project="roguelike", signature=("Job / Format",), tidy_lapsed=True, **RED_BASE),
        failure(project="roguelike", number=2, head="agent/b", signature=("tests/test_b.py::t",)),
    ]
    assert moves("roguelike", red=red) == [fix_plan.HOLD, fix_plan.DISPATCH]


def test_only_a_direct_default_branch_is_owned_by_tidy():
    formatting = failure(project="roguelike", signature=("Job / Format",), **RED_BASE)
    assert fix_plan.owned_by_tidy(formatting, frozenset({"roguelike"}))
    assert not fix_plan.owned_by_tidy(formatting, frozenset())
    a_pr = failure(project="roguelike", signature=("Job / Format",))
    assert not fix_plan.owned_by_tidy(a_pr, frozenset({"roguelike"}))
    assert "Job / Format" in fix_plan.tidy_note(formatting) and "tidy" in (
        fix_plan.tidy_note(formatting)
    )


def test_a_gated_default_branch_red_on_formatting_still_gets_its_fixer():
    """Inert for a gated project: nothing tidies it."""
    red = [failure(signature=("Lint + hook-script tests / Format",), **RED_BASE)]
    assert moves(red=red) == [fix_plan.DISPATCH]


def test_a_formatting_red_with_anything_else_in_it_still_gets_its_fixer():
    sig = ("Lint + hook-script tests / Format", "tests/test_a.py::t")
    red = [failure(project="roguelike", signature=sig, **RED_BASE)]
    assert moves("roguelike", red=red) == [fix_plan.DISPATCH]


def test_the_signature_is_the_failed_ids_sorted_and_deduped():
    assert fix_plan.signature_from_logs([SUMMARY]) == (
        "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
        "tests/test_x.py::test_y",
    )


CAPTURED_FAILED = "\n".join(
    [
        "=================================== FAILURES ===================================",
        "_____________________________ test_the_runner _____________________________",
        "E   AssertionError: the window never appeared",
        "----------------------------- Captured stdout call -----------------------------",
        "FAILED tests/x.py::y",
        "scripts/x.py:1:1: E501 line too long",
        "------------------------------ Captured log call -------------------------------",
        "ERROR tests/z.py::w - logged by the driver",
        "_____________________________ test_the_next _____________________________",
        "----------------------------- Captured stderr call -----------------------------",
        "FAILED tests/q.py::r",
        "=========================== short test summary info ============================",
        "FAILED tests/test_e2e.py::test_the_runner - AssertionError: the window never appeared",
        "FAILED tests/test_e2e.py::test_the_next - assert 0",
        "========================= 2 failed, 9 passed in 3.2s ==========================",
    ]
)


def test_a_failed_line_a_test_printed_is_not_a_failure():
    """3320be4a: agent-terminal's `fake_pytest` prints `FAILED tests/x.py::y` on purpose,
    pytest showed it under `Captured stdout call`, and the dispatch named that as a red
    test. Only what lies outside a captured section is pytest's own report."""
    assert fix_plan.signature_from_logs([CAPTURED_FAILED]) == (
        "tests/test_e2e.py::test_the_next",
        "tests/test_e2e.py::test_the_runner",
    )


def test_a_captured_section_is_read_through_a_job_logs_prefix():
    prefixed = "\n".join(
        f"Tests\tRun tests\t2026-12-01T01:43:42.6787502Z {line}"
        for line in CAPTURED_FAILED.splitlines()
    )
    assert fix_plan.signature_from_logs([prefixed]) == (
        "tests/test_e2e.py::test_the_next",
        "tests/test_e2e.py::test_the_runner",
    )


def test_uncaptured_keeps_every_line_outside_a_captured_section():
    assert fix_plan.uncaptured("") == []
    assert fix_plan.uncaptured("a\nFAILED t.py::x") == ["a", "FAILED t.py::x"]
    kept = fix_plan.uncaptured(CAPTURED_FAILED)
    assert "FAILED tests/x.py::y" not in kept and "FAILED tests/q.py::r" not in kept
    assert "E   AssertionError: the window never appeared" in kept
    # A captured section the log ends inside drops what follows: what a test printed.
    assert fix_plan.uncaptured("---- Captured stdout call ----\nFAILED t.py::x") == []


def test_a_lint_finding_is_keyed_by_file_not_by_line():
    """The line moves with every edit; the file is what two runs share."""
    assert fix_plan.signature_from_logs([LINT]) == (
        "lint scripts/lint-all.py",
        "lint scripts/other.py",
    )


# ruff's default `full` output names the file on a ` --> ` line under the rule, and
# detect-secrets on a `Location:` line; both as a gate job log carries them.
RUFF_FULL = (
    "Lint\tLint\t2026-12-14T21:28:12.0190921Z   pythonLocation: /opt/hostedtoolcache/x64\n"
    "Lint\tLint\t2026-12-14T21:28:14.3Z RUF043 Pattern passed to `match=` contains metacharacters\n"
    "Lint\tLint\t2026-12-14T21:28:14.3Z   --> tests/test_router_deploy.py:62:54\n"
    "Pre-commit gate\tRun every hook\t2026-12-14T21:28:44.8Z    --> tests/test_router.py:111:5\n"
    "Pre-commit gate\tRun every hook\t2026-12-14T21:28:52.1Z ERROR: Potential secrets about to be"
    " committed to git repo!\n"
    "Pre-commit gate\tRun every hook\t2026-12-14T21:28:52.1Z Secret Type: Secret Keyword\n"
    "Pre-commit gate\tRun every hook\t2026-12-14T21:28:52.1Z Location:    offline_ai/clients.py:27\n"
)


def test_ruff_full_output_and_detect_secrets_are_keyed_by_the_file_they_name():
    """Two consumers' mains red on their own ruff and detect-secrets findings fell back to
    the job names they share, `Lint / ...` and `Pre-commit gate / ...`, so the pair read
    as one harness failure and went to a devkit session with nothing to fix (edb01a3c)."""
    assert fix_plan.signature_from_logs([RUFF_FULL]) == (
        "lint offline_ai/clients.py",
        "lint tests/test_router.py",
        "lint tests/test_router_deploy.py",
    )


def test_the_message_after_the_id_is_not_part_of_the_signature():
    """It carries a value or a line number that differs between two runs of the same
    failure, and a signature that changed every run would never match its own PR."""
    one = fix_plan.signature_from_logs(["FAILED tests/t.py::a - assert 1 == 2"])
    two = fix_plan.signature_from_logs(["FAILED tests/t.py::a - assert 3 == 4"])
    assert one == two == ("tests/t.py::a",)


def test_without_an_artifact_the_failed_steps_are_the_signature():
    jobs = [
        {
            "name": "Tests",
            "conclusion": "failure",
            "steps": [
                {"name": "Set up", "conclusion": "success"},
                {"name": "Application suite", "conclusion": "failure"},
            ],
        },
        {"name": "Lint", "conclusion": "success", "steps": []},
        {"name": "Drift", "conclusion": "failure", "steps": [SET_UP]},
    ]
    assert fix_plan.signature_from_jobs(jobs) == ("Drift", "Tests / Application suite")


SET_UP = {"name": "Set up job", "conclusion": "success"}
# carameli PR Gate run 37363944090, as `gh run view --json jobs` gave it: the run failed,
# and its only non-green job was one no hosted runner ever picked up.
UNACQUIRED = [
    {"name": "Backend unit + integration", "conclusion": "cancelled", "steps": []},
    {"name": "Lint", "conclusion": "success", "steps": [SET_UP]},
]
UNACQUIRED_SIG = ("Backend unit + integration (never started a step)",)


def test_a_job_that_never_started_a_step_is_named_as_one():
    """The run's signature was empty -- a cancelled job was not a failure -- so its fixer
    was told "see the run" and that no artifact came down, with no hint the job never ran."""
    assert fix_plan.signature_from_jobs(UNACQUIRED) == UNACQUIRED_SIG
    assert fix_plan.is_unstarted(UNACQUIRED_SIG)
    failed = [{"name": "Drift", "conclusion": "failure", "steps": []}]
    assert fix_plan.signature_from_jobs(failed) == ("Drift (never started a step)",)


def test_a_cancelled_job_beside_a_real_failure_is_its_collateral():
    """A matrix's fail-fast cancels the queued siblings; naming them would make the
    signature of one failure depend on how far the others got."""
    jobs = [
        {
            "name": "Tests",
            "conclusion": "failure",
            "steps": [{"name": "Suite", "conclusion": "failure"}],
        },
        *UNACQUIRED,
    ]
    assert fix_plan.signature_from_jobs(jobs) == ("Tests / Suite",)
    assert not fix_plan.is_unstarted(("Tests / Suite", *UNACQUIRED_SIG))
    assert not fix_plan.is_unstarted(())


def test_a_first_attempt_no_runner_started_is_re_run_in_place_not_fixed():
    unstarted = failure(signature=UNACQUIRED_SIG, run_id="37363944090", attempt=1)
    [decision] = fix_plan.plan([unstarted], "v0-11-21", PREFIXES)
    assert decision.action == fix_plan.RERUN
    assert "run 37363944090's failed jobs are re-run once" in decision.note
    assert fix_plan.reruns_in_place(unstarted)


def test_a_second_attempt_no_runner_started_gets_its_fixer():
    """Once is luck; the same twice is a workflow whose job cannot start, and that is
    code. An unread attempt (0) or no run to re-run is not re-run either."""
    for unstarted in (
        failure(signature=UNACQUIRED_SIG, run_id="7", attempt=2),
        failure(signature=UNACQUIRED_SIG, run_id="7", attempt=0),
        failure(signature=UNACQUIRED_SIG, run_id="", attempt=1),
    ):
        [decision] = fix_plan.plan([unstarted], "v0-11-21", PREFIXES)
        assert decision.action == fix_plan.DISPATCH, unstarted
    assert not fix_plan.reruns_in_place(failure(signature=UNACQUIRED_SIG, run_id=""))


# social-scraper #90's PR Gate run 39137365237: public ECR answered the postgres service
# image's pull with `toomanyrequests`, so `Tests` failed before any step of the workflow.
SERVICE_PULL_SIG = ("Tests / Initialize containers",)


def test_a_job_red_in_the_runners_own_setup_ran_no_workflow_step():
    assert fix_plan.is_runner_side(SERVICE_PULL_SIG)
    assert fix_plan.is_runner_side(("Drift / Set up job", *UNACQUIRED_SIG))
    assert all(fix_plan.is_runner_side((f"x / {step}",)) for step in fix_plan.RUNNER_STEPS)
    assert not fix_plan.is_unstarted(SERVICE_PULL_SIG), "it did start a step: the runner's"
    assert not fix_plan.is_runner_side(("Tests / Initialize containers", "Lint / Ruff"))
    assert not fix_plan.is_runner_side(("Tests",)), "a job with no step named is not known"
    assert not fix_plan.is_runner_side(())


def test_a_job_red_only_in_its_checkout_is_runner_side():
    """The checkout fetches the commit before any line of it runs: personal-website's run
    50486206525 failed it on "Failed to connect to github.com port 443" (adbeb045)."""
    assert fix_plan.is_runner_side(("Tests / Run actions/checkout@v7",))
    assert fix_plan.is_runner_side(("Tests / Run actions/checkout@v4", "Lint / Set up job"))
    assert not fix_plan.is_runner_side(("Tests / Run actions/checkout@v7", "Lint / Ruff"))
    assert not fix_plan.is_runner_side(("Run actions/checkout@v7",)), "a job, not a step"
    assert fix_plan.is_runner_step("Run actions/checkout@v7")
    assert fix_plan.is_runner_step("Set up job")
    assert not fix_plan.is_runner_step("Run pytest")


def test_a_first_attempt_red_in_the_runners_setup_is_re_run_in_place_not_fixed():
    """#90 and #91 were each sent a fixer, which could only have found the registry's
    refusal; `gh run rerun --failed` asks the registry again and costs no session."""
    pulled = failure(signature=SERVICE_PULL_SIG, run_id="39137365237", attempt=1)
    [decision] = fix_plan.plan([pulled], "v0-11-21", PREFIXES)
    assert decision.action == fix_plan.RERUN and fix_plan.reruns_in_place(pulled)
    assert "the runner never set it up, so run 39137365237's failed jobs are re-run once" in (
        decision.note
    )
    again = failure(signature=SERVICE_PULL_SIG, run_id="39137365237", attempt=2)
    [decision] = fix_plan.plan([again], "v0-11-21", PREFIXES)
    assert decision.action == fix_plan.DISPATCH, "twice is a workflow naming what cannot be had"


def test_the_artifact_wins_over_the_steps_and_a_conflict_comes_first():
    jobs = [{"name": "Tests", "conclusion": "failure", "steps": [SET_UP]}]
    assert fix_plan.signature(True, [SUMMARY], jobs) == (
        fix_plan.CONFLICT,
        "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
        "tests/test_x.py::test_y",
    )
    assert fix_plan.signature(False, [], jobs) == ("Tests",)
    assert fix_plan.signature(True, [], []) == (fix_plan.CONFLICT,)


def test_a_signature_is_vendored_only_when_every_id_is():
    assert fix_plan.is_vendored(("scripts/hooks/tests/test_untested_symbols.py::t",))
    assert not fix_plan.is_vendored(
        ("scripts/hooks/tests/test_untested_symbols.py::t", "tests/test_b.py::u")
    )
    assert not fix_plan.is_vendored(())


def test_a_projects_own_test_beside_the_vendored_ones_is_not_vendored():
    """carameli keeps `test_codex_hooks_contract.py` in `scripts/hooks/tests/`, outside the
    MANIFEST. Red on an adoption, it is carameli's to fix on the adoption branch."""
    own = "scripts/hooks/tests/test_codex_hooks_contract.py::test_drop"
    assert not fix_plan.is_vendored((own,))
    assert not fix_plan.in_vendored_tier(f"lint {fix_plan.entry_path(own)}", ("scripts/hooks/",))
    assert fix_plan.in_vendored_tier("lint scripts/hooks/stop.py", ("scripts/hooks/",))
    assert fix_plan.in_vendored_tier(".pre-commit-config.yaml", (".pre-commit-config.yaml",))


VENDORED_FILE = "scripts/hooks/tests/test_repo_contract.py"
FIXTURE_TESTS = '''
def test_whole():
    assert (ROOT / "scripts/run-tests.py").is_file()


def test_segments(case):
    """Checks scripts/run-tests.py only in words: the code below is what decides."""
    assert (ROOT / ".claude" / "settings.json").is_file()


def test_mentions_only():
    """Mirrors scripts/lint-all.py, as the runner does."""
    assert toolchain.rerun_in_venv


class TestNested:
    def test_inner(self):
        assert ".devkit.toml"
'''


def test_a_vendored_test_is_read_for_the_project_owned_file_it_checks(tmp_path):
    """sports_betting #67 was red on the vendored lint-runner contract, which reads the
    project's own `scripts/lint-all.py` -- the one thing a devkit session cannot fix."""
    (tmp_path / VENDORED_FILE).parent.mkdir(parents=True)
    (tmp_path / VENDORED_FILE).write_text(FIXTURE_TESTS, encoding="utf-8")

    def subject(name: str) -> str:
        return fix_plan.project_owned_subject(f"{VENDORED_FILE}::{name}", tmp_path)

    assert subject("test_whole") == "scripts/run-tests.py"
    assert subject("test_segments[a-b]") == ".claude/settings.json"
    assert subject("TestNested::test_inner") == ".devkit.toml"
    # Named in the docstring alone, it is a test of something else.
    assert subject("test_mentions_only") == ""
    assert subject("test_gone") == ""
    assert subject("") == ""


def test_an_unreadable_or_project_owned_test_names_no_subject(tmp_path):
    assert fix_plan.project_owned_subject(f"{VENDORED_FILE}::test_whole", tmp_path) == ""
    own = tmp_path / "tests" / "test_x.py"
    own.parent.mkdir()
    own.write_text(FIXTURE_TESTS, encoding="utf-8")
    assert fix_plan.project_owned_subject("tests/test_x.py::test_whole", tmp_path) == ""


def test_the_lint_runner_contract_is_read_as_a_check_of_the_projects_runner():
    """The live test the sports_betting #67 report named, read off devkit's own copy."""
    entry = (
        f"{VENDORED_FILE}::"
        "test_the_lint_runner_reruns_under_the_tree_venv_rather_than_skip_its_linters"
    )
    assert fix_plan.project_owned_subject(entry) == "scripts/lint-all.py"


@pytest.mark.parametrize(
    ("name", "subject"),
    [
        ("test_instruction_files_stay_under_500_lines", "CLAUDE.md"),
        # Reads only the rules: no `CLAUDE.md` in it or in a helper it calls.
        ("test_rule_frontmatter_has_required_fields", ""),
    ],
)
def test_an_instruction_file_contract_is_read_through_its_helper(name, subject):
    """tvshell's `CLAUDE.md` reached 500 lines on 2026-12-25. The test names that file only
    inside `_instruction_files()`, so the red went to a devkit session as the harness's."""
    assert fix_plan.project_owned_subject(f"{VENDORED_FILE}::{name}") == subject


def test_a_helper_is_followed_one_call_deep_and_its_docstring_skipped(tmp_path):
    (tmp_path / VENDORED_FILE).parent.mkdir(parents=True)
    (tmp_path / VENDORED_FILE).write_text(
        'def _deep():\n    return "CLAUDE.md"\n\n\n'
        'def _near():\n    """Not .devkit.toml."""\n    return _deep()\n\n\n'
        "def test_near():\n    assert _deep()\n\n\n"
        "def test_far():\n    assert _near()\n",
        encoding="utf-8",
    )
    said = {
        name: fix_plan.project_owned_subject(f"{VENDORED_FILE}::{name}", tmp_path)
        for name in ("test_near", "test_far")
    }
    assert said == {"test_near": "CLAUDE.md", "test_far": ""}


def test_the_vendored_paths_are_sync_devkits_manifest():
    known = fix_plan.vendored_paths()
    assert known is not None
    assert "scripts/hooks/tests/test_untested_symbols.py" in known
    assert "scripts/hooks/tests/test_codex_hooks_contract.py" not in known


def test_an_unreadable_manifest_falls_back_to_the_directory(monkeypatch):
    monkeypatch.setattr(fix_plan, "vendored_paths", lambda: None)
    assert fix_plan.is_vendored(("scripts/hooks/tests/test_codex_hooks_contract.py::t",))


# --- the two shapes that never get an agent -------------------------------------------


def test_a_release_branch_is_recognised():
    assert fix_plan.is_release("release/v0.11.22")
    assert not fix_plan.is_release("agent/release-notes-0918")


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        ("agent/auto/devkit-upgrade-v0-11-21-0917", "v0-11-21"),
        ("agent/auto/devkit-upgrade-v0-11-21-0917-2", "v0-11-21"),
        ("agent/devkit-upgrade-v0-10-2-0816", "v0-10-2"),
        ("agent/sweep-labels-0904", ""),
        ("agent/auto/devkit-upgrade-", ""),
    ],
)
def test_the_adopted_tag_is_read_off_the_branch(head, expected):
    """The date suffix and the same-day counter are `worktree.plan_new`'s, and neither
    may be mistaken for part of the version."""
    assert fix_plan.adoption_tag(head, PREFIXES) == expected


# --- the plan -----------------------------------------------------------------------


def actions(decisions):
    return [(d.action, [f"{f.project}#{f.number}" for f in d.failures]) for d in decisions]


def test_one_vendored_failure_across_consumers_is_one_decision_for_devkit():
    """The v0.11.21 fan-out: three consumers red on the same vendored test are one
    devkit defect, and the eight sessions the per-PR dropdown cost are what this rule
    refuses to spend again."""
    red = [
        failure(project="carameli", number=412),
        failure(project="roguelike", number=16),
        failure(project="ibkr_trader", number=88),
    ]
    decisions = fix_plan.plan(red, "v0-11-21", PREFIXES)
    assert actions(decisions) == [
        (fix_plan.UPSTREAM, ["carameli#412", "ibkr_trader#88", "roguelike#16"])
    ]
    assert "3 projects" in decisions[0].note


def test_the_same_vendored_failure_in_one_project_is_that_projects_own():
    """One consumer red on a vendored test may be that consumer's baseline, and sending
    it to devkit would be guessing. Two is the evidence."""
    decisions = fix_plan.plan([failure()], "v0-11-21", PREFIXES)
    assert actions(decisions) == [(fix_plan.DISPATCH, ["carameli#412"])]


def test_a_shared_signature_that_is_not_vendored_is_still_one_per_project():
    """Two projects failing their own `tests/` on the same id are two projects."""
    red = [
        failure(project="a", number=1, signature=("tests/test_x.py::t",)),
        failure(project="b", number=2, signature=("tests/test_x.py::t",)),
    ]
    assert actions(fix_plan.plan(red, "v0-11-21", PREFIXES)) == [
        (fix_plan.DISPATCH, ["a#1"]),
        (fix_plan.DISPATCH, ["b#2"]),
    ]


def test_a_release_pr_is_skipped_and_says_why():
    """Red by construction: `test_fallback_devkit_ref_tracks_the_newest_tag` fails until
    the tag exists, and an agent sent at it can only fail or force."""
    expected = f"tests/test_new_project.py::{fix_plan.RELEASE_TEST}"
    red = [failure(head="release/v0.11.22", signature=(expected,))]
    (decision,) = fix_plan.plan(red, "v0-11-21", PREFIXES)
    assert decision.action == fix_plan.SKIP
    assert "red by construction" in decision.note


@pytest.mark.parametrize(
    "signature",
    [
        (f"tests/test_new_project.py::{fix_plan.RELEASE_TEST}", "tests/test_x.py::other"),
        (),  # a red `pre-commit` alone names no test: `ruff format` on #857
    ],
)
def test_a_release_pr_red_beyond_the_newest_tag_test_gets_a_fixer(signature):
    """17060e27, c9d428c8, 4426677a: #857 sat red three days on `ruff format` and a
    second test, which `release-pipeline.gate_verdict` will not merge, while the plan
    skipped it as red by construction -- and consumers' `adopted:` tasks waited on it."""
    red = [failure(head="release/v0.11.103", number=857, signature=signature)]
    (decision,) = fix_plan.plan(red, "v0-11-102", PREFIXES)
    assert decision.action == fix_plan.DISPATCH


def test_an_adoption_of_an_older_release_is_skipped_as_superseded():
    red = [failure(head="agent/auto/devkit-upgrade-v0-11-20-0916")]
    (decision,) = fix_plan.plan(red, "v0-11-21", PREFIXES)
    assert decision.action == fix_plan.SKIP
    assert "superseded" in decision.note and "v0-11-21" in decision.note
    (as_written,) = fix_plan.plan(red, "v0.11.21", PREFIXES)
    assert as_written == decision, "the tag as git writes it is compared as a branch slug"


def test_an_unknown_newest_release_calls_nothing_superseded():
    """`latest_tag` is empty when git cannot say, and that must not silently skip every
    adoption on the machine."""
    red = [failure(head="agent/auto/devkit-upgrade-v0-11-20-0916")]
    (decision,) = fix_plan.plan(red, "", PREFIXES)
    assert decision.action == fix_plan.DISPATCH


def test_a_nightly_is_never_read_as_a_release_or_an_adoption():
    red = [
        failure(kind=fix_plan.NIGHTLY, head="", workflow="Nightly", number=7, sha="", run_id="99")
    ]
    (decision,) = fix_plan.plan(red, "v0-11-21", PREFIXES)
    assert decision.action == fix_plan.DISPATCH


def test_the_plan_is_in_a_stable_order():
    red = [
        failure(project="b", number=2, signature=("t",)),
        failure(project="a", number=9, signature=("u",)),
    ]
    assert actions(fix_plan.plan(red, "", PREFIXES)) == [
        (fix_plan.DISPATCH, ["a#9"]),
        (fix_plan.DISPATCH, ["b#2"]),
    ]


def test_describe_names_the_reason_and_the_first_few_ids():
    many = failure(signature=tuple(f"tests/t.py::t{i}" for i in range(6)))
    text = fix_plan.describe(many)
    assert text.startswith("1 check failing: tests/t.py::t0")
    assert "(+2 more)" in text
    bare = failure(signature=())
    assert "no artifact" in fix_plan.describe(bare) and bare.url in fix_plan.describe(bare)
    nightly = failure(kind=fix_plan.NIGHTLY, workflow="Nightly", signature=("tests/t.py::a",))
    assert fix_plan.describe(nightly).startswith("Nightly workflow failing on origin/main")


# --- the ledger ---------------------------------------------------------------------


def test_a_conflict_is_its_own_decision_and_never_grouped_upstream():
    red = [
        failure(project="a", number=1, signature=(fix_plan.CONFLICT, *VENDORED_SIG)),
        failure(project="b", number=2, signature=VENDORED_SIG),
    ]
    decisions = fix_plan.plan(red, "v0-11-21", PREFIXES)
    assert actions(decisions) == [
        (fix_plan.RESOLVE, ["a#1"]),
        (fix_plan.DISPATCH, ["b#2"]),
    ]


# --- the report ---------------------------------------------------------------------


# --- a red default branch -----------------------------------------------------------


def red_main(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.BRANCH,
        "project": "devkit",
        "number": 0,
        "head": "",
        "base": "main",
        "sha": "fb17a31",
        "run_id": "35471200282",
        "workflow": "PR Gate",
        "url": "u/run",
        "reason": "",
        "signature": ("tests/test_new_project.py::" + fix_plan.RELEASE_TEST,),
    }
    base.update(fields)
    return failure(**base)


def test_a_pr_behind_its_base_is_updated_not_fixed_unless_it_conflicts():
    """#379 was red on a pip-audit finding master had already fixed, and the session
    sent at it did nothing but merge master in. A conflict still goes to the resolver:
    GitHub cannot update a conflicted branch."""
    behind = failure(number=1, head="agent/a", signature=("tests/t.py::a",), behind=True)
    conflicted = failure(number=2, head="agent/b", signature=(fix_plan.CONFLICT,), behind=True)
    plain = failure(number=3, head="agent/c", signature=("tests/t.py::a",))
    decisions = fix_plan.plan([behind, conflicted, plain], "v0-11-23", PREFIXES)
    assert actions(decisions) == [
        (fix_plan.UPDATE, ["carameli#1"]),
        (fix_plan.RESOLVE, ["carameli#2"]),
        (fix_plan.DISPATCH, ["carameli#3"]),
    ]
    assert decisions[0].note.endswith("behind origin/main")
    assert "sent" not in fix_ledger.render(decisions, {}).splitlines()[0]
    assert fix_ledger.render(decisions, {}).splitlines()[0].startswith("update   carameli #1")


def test_a_red_pr_that_just_moved_is_left_to_the_session_that_opened_it():
    """`land.py` hands a red gate back to its session, on whichever PC that is. The free
    answers -- an update, a resolver for what cannot merge -- do not wait."""
    red = failure(number=1, head="agent/a", signature=("tests/t.py::a",), settling=True)
    behind = failure(number=2, head="agent/b", behind=True, settling=True)
    conflicted = failure(number=3, head="agent/c", signature=(fix_plan.CONFLICT,), settling=True)
    decisions = fix_plan.plan([red, behind, conflicted], "v0-11-23", PREFIXES)
    assert sorted(actions(decisions)) == sorted(
        [
            (fix_plan.HOLD, ["carameli#1"]),
            (fix_plan.UPDATE, ["carameli#2"]),
            (fix_plan.RESOLVE, ["carameli#3"]),
        ]
    )
    [held] = [one for one in decisions if one.action == fix_plan.HOLD]
    assert held.note.endswith(fix_plan.SETTLING_WHY)
    assert fix_plan.settling_hold(failure()) is None


def test_a_conflict_only_github_reports_is_an_update_that_says_so():
    """#538: GitHub said `CONFLICTING`, git merged it with origin/main cleanly, and the
    resolver sent at it had nothing to do but record the merge parent."""
    phantom = failure(
        number=538,
        head="agent/fix-x",
        reason="merge conflict",
        signature=(),
        behind=True,
        merges_clean=True,
    )
    decisions = fix_plan.plan([phantom], "v0-11-23", PREFIXES)
    assert actions(decisions) == [(fix_plan.UPDATE, ["carameli#538"])]
    assert decisions[0].note.endswith(
        "GitHub says conflicting, git merges it with origin/main cleanly"
    )


def test_a_failure_is_named_by_its_pr_its_branch_or_its_default_branch():
    assert fix_plan.name_of(failure()) == "#412"
    assert fix_plan.name_of(failure(kind=fix_plan.NIGHTLY, number=7)) == "#7"
    assert fix_plan.name_of(failure(kind=fix_plan.COMMIT, number=0, head="agent/i")) == "agent/i"
    assert fix_plan.name_of(red_main()) == "origin/main"
    backlog = red_main(kind=fix_plan.LEDGER, signature=("agent-report devkit [a] x2", "b"))
    assert fix_plan.name_of(backlog) == "ledger"
    assert fix_plan.describe(backlog) == (
        "2 open group(s) on the harness-defect ledger: agent-report devkit [a] x2, b"
    )


def test_dependabots_red_is_named_described_and_told_from_any_other_pr():
    found = failure(
        kind=fix_plan.DEPENDABOT,
        number=0,
        title="Dependabot in carameli: 1 update job(s) failing",
        signature=("run sqlalchemy: dependency_file_content_not_changed",),
    )
    assert fix_plan.name_of(found) == "dependabot"
    assert fix_plan.describe(found) == (
        "Dependabot in carameli: 1 update job(s) failing: "
        "run sqlalchemy: dependency_file_content_not_changed"
    )
    assert fix_plan.is_dependabot(found)
    assert fix_plan.is_dependabot(failure(head="dependabot/uv/urllib3-2.8.0"))
    assert not fix_plan.is_dependabot(failure(head="agent/dependabot-config"))
    [placed] = fix_plan.plan([found], "", ())
    assert placed.action == fix_plan.DISPATCH, "a fresh branch off its base, like a nightly"


def test_the_release_test_is_the_one_the_pipeline_expects_red():
    """One spelling, in two files: the pipeline judges a release PR by it, and the plan
    reads a red default branch by it."""
    pipeline = load_script("scripts/release-pipeline.py")
    assert fix_plan.RELEASE_TEST == pipeline.EXPECTED_RED_TEST


def test_a_release_commits_red_is_skipped_out_loud_and_any_other_red_main_is_sent():
    assert fix_plan.is_release_red(("tests/test_new_project.py::" + fix_plan.RELEASE_TEST,))
    assert not fix_plan.is_release_red(())
    assert not fix_plan.is_release_red((fix_plan.RELEASE_TEST, "tests/t.py::other"))
    decisions = fix_plan.plan(
        [red_main(), red_main(project="carameli", signature=("tests/t.py::other",))],
        "v0-11-23",
        PREFIXES,
    )
    assert actions(decisions) == [
        (fix_plan.SKIP, ["devkit#0"]),
        (fix_plan.DISPATCH, ["carameli#0"]),
    ]
    assert "red by construction" in decisions[0].note and "tag exists" in decisions[0].note
    assert fix_plan.skip_reason(decisions[0].failures[0], "v0-11-23", PREFIXES) == (
        decisions[0].note
    )
    assert fix_plan.skip_reason(decisions[1].failures[0], "v0-11-23", PREFIXES) == ""
    assert fix_plan.describe(decisions[1].failures[0]).startswith(
        "PR Gate workflow failing on origin/main: tests/t.py::other"
    )


def test_an_unread_red_branch_is_skipped_out_loud_and_still_holds_its_prs():
    """6a7d386f: carameli's master was red on `Lint / Lint`, every `gh` read of the run
    failed, and the empty signature was escalated as blind-evidence with no session
    sent. Unread is skipped, so nothing is spent, and its base is still red."""
    unread = red_main(project="carameli", base="master", signature=(), unread=True)
    held = failure(number=1, head="agent/a", base="master", signature=("tests/t.py::a",))
    decisions = fix_plan.plan([unread, held], "v0-11-23", PREFIXES)
    assert actions(decisions) == [
        (fix_plan.SKIP, ["carameli#0"]),
        (fix_plan.HOLD, ["carameli#1"]),
    ]
    assert decisions[0].note.startswith("unread: ") and "next pass" in decisions[0].note


def test_a_signature_names_nothing_when_it_is_empty_or_a_conflict_alone():
    assert fix_plan.names_nothing(())
    assert fix_plan.names_nothing((fix_plan.CONFLICT,))
    assert not fix_plan.names_nothing((fix_plan.CONFLICT, "Lint / Lint"))
    assert not fix_plan.names_nothing(("Lint / Lint",))


# --- a red default branch holds its own PRs -------------------------------------------


def test_a_red_default_branch_holds_its_prs_and_nightlies_and_frees_only_updates():
    """The 09-19 pass sent carameli's master, #379 and #381 three sessions in the same
    second for what was one cause. Every PR against a red base inherits its failure,
    so the base's fixer goes alone; a behind PR is still a free update, a refused
    commit is pre-commit's verdict and not the base's, and another base is untouched."""
    red = red_main(project="carameli", signature=("tests/t.py::a",))
    inherits = failure(number=1, head="agent/a", signature=("tests/t.py::a",))
    other = failure(number=2, head="agent/b", signature=("tests/t.py::b",))
    behind = failure(number=3, head="agent/c", signature=("tests/t.py::a",), behind=True)
    conflicted = failure(number=4, head="agent/d", signature=(fix_plan.CONFLICT,))
    nightly = failure(kind=fix_plan.NIGHTLY, number=5, head="", signature=("tests/t.py::n",))
    refused = failure(kind=fix_plan.COMMIT, number=0, head="agent/e", signature=("x refused",))
    elsewhere = failure(number=6, head="agent/f", base="develop", signature=("tests/t.py::a",))
    decisions = fix_plan.plan(
        [red, inherits, other, behind, conflicted, nightly, refused, elsewhere],
        "v0-11-23",
        PREFIXES,
    )
    assert actions(decisions) == [
        (fix_plan.HOLD, ["carameli#5"]),
        (fix_plan.HOLD, ["carameli#1"]),
        (fix_plan.HOLD, ["carameli#2"]),
        (fix_plan.UPDATE, ["carameli#3"]),
        (fix_plan.HOLD, ["carameli#4"]),
        (fix_plan.DISPATCH, ["carameli#0"]),
        (fix_plan.DISPATCH, ["carameli#6"]),
        (fix_plan.DISPATCH, ["carameli#0"]),
    ]
    assert decisions[5].failures[0].kind == fix_plan.BRANCH
    assert decisions[7].failures[0].kind == fix_plan.COMMIT
    assert decisions[0].note.startswith("held: origin/main is red in carameli")
    assert "held     carameli #1 -- held: origin/main" in fix_ledger.render(decisions, {})


def _nightly(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.NIGHTLY,
        "project": "ibkr_trader",
        "number": 69,
        "head": "",
        "workflow": "Nightly",
        "signature": ("Full suite / Ruff lint",),
        "sha": "59a4ef5aaaaa",
        "tip": "b31b60cbbbbb",
        "rerun_file": "nightly.yml",
    }
    return failure(**(base | fields))


def test_a_nightly_red_before_its_bases_tip_is_re_run_there_not_fixed():
    """85219e18: ibkr_trader's Nightly went red at 59a4ef5, main carried the fix an
    hour later, and the fixer sent at the old run spent its session finding that out."""
    [decision] = fix_plan.plan([_nightly()], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.RERUN
    assert decision.note.startswith("Nightly workflow failing on origin/main")
    assert "its red run is at 59a4ef5aa, origin/main at b31b60cbb: re-running it there" in (
        decision.note
    )
    assert fix_plan.RERUN in fix_plan.NO_SESSION


def test_a_nightly_red_at_the_tip_or_unreadable_or_not_dispatchable_gets_its_fixer():
    """Red at the tip is a failure to fix; with no tip read, or a workflow that takes
    no `workflow_dispatch`, nothing can be re-run, so the fixer goes as before."""
    for nightly in (
        _nightly(sha="b31b60cbbbbb"),
        _nightly(tip=""),
        _nightly(rerun_file=""),
    ):
        [decision] = fix_plan.plan([nightly], "v0-11-23", PREFIXES)
        assert decision.action == fix_plan.DISPATCH, nightly


def test_a_nightly_whose_jobs_never_started_is_re_run_at_the_tip_when_it_predates_it():
    """Running the workflow at the tip answers both questions at once; re-running the
    old run in place would only say whether a runner turns up for an old commit."""
    stale = _nightly(signature=UNACQUIRED_SIG, run_id="55", attempt=1)
    assert fix_plan.reruns_at_tip(stale) and not fix_plan.reruns_in_place(stale)
    [decision] = fix_plan.plan([stale], "v0-11-23", PREFIXES)
    assert decision.note.endswith("re-running it there")
    at_tip = _nightly(signature=UNACQUIRED_SIG, run_id="55", attempt=1, sha="b31b60cbbbbb")
    assert fix_plan.reruns_in_place(at_tip)
    [decision] = fix_plan.plan([at_tip], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.RERUN and "re-run once" in decision.note


def _local(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.LOCAL,
        "project": "carameli",
        "number": 0,
        "head": "",
        "url": "",
        "reason": "",
        "workflow": "Local E2E",
        "signature": ("tests/test_tasks_live.py::test_every_picker_draws",),
        "sha": "59a4ef5aaaaa",
        "tip": "59a4ef5aaaaa",
    }
    return failure(**(base | fields))


def test_a_local_e2e_red_at_the_tip_gets_its_fixer_on_a_fresh_branch():
    [decision] = fix_plan.plan([_local()], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.DISPATCH
    assert decision.note.startswith("Local E2E failing on origin/main on this machine: ")
    assert fix_plan.name_of(_local()) == "origin/main (local e2e)"


def test_a_local_e2e_red_the_tip_has_moved_past_is_held_for_the_next_local_run():
    """No run can be dispatched at the tip, so a stale local red waits for the night's
    re-test: a fixer's own merged PR moves the tip, and a session sent at the red it
    fixed would be re-sent every RESEND_AFTER until the scheduled job ran again."""
    stale = _local(tip="b31b60cbbbbb")
    assert fix_plan.is_stale_local(stale)
    [decision] = fix_plan.plan([stale], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.HOLD
    assert decision.note.endswith(
        "its red run is at 59a4ef5aa, origin/main at b31b60cbb: "
        "the next scheduled local run re-tests the tip"
    )


def test_a_runtime_health_red_is_sent_however_far_the_tip_has_moved():
    """271fa7fc: a health red is what installed programs did in use, not a test of the
    commit, so a re-test at a moved tip proves nothing and waiting lost the red."""
    moved = _local(workflow=fix_plan.RUNTIME_HEALTH, tip="b31b60cbbbbb")
    assert not fix_plan.is_stale_local(moved)
    [decision] = fix_plan.plan([moved], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.DISPATCH


def test_a_runtime_health_red_read_before_a_newer_deploy_is_held_for_the_next_run():
    """2e7700f0: tvshell's #92 fixed two crash ids and was deployed, and a second fixer
    went at the red read before that install, to find the check already reading zero."""
    stale = _local(workflow=fix_plan.RUNTIME_HEALTH, redeployed="2c4cdc1aaaaa")
    [decision] = fix_plan.plan([stale], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.HOLD
    assert decision.note.endswith(
        "its red run is at 59a4ef5aa, and 2c4cdc1aa was deployed cleanly since: "
        "the next health run reads only what happened after that install"
    )
    assert decision.note == fix_plan.redeployed_note(stale)
    other = _local(redeployed="2c4cdc1aaaaa")
    assert fix_plan.local_hold(other) is None, "only a health red's window is a deploy's"
    [sent] = fix_plan.plan([other], "v0-11-23", PREFIXES)
    assert sent.action == fix_plan.DISPATCH


def test_a_runtime_health_red_of_checks_the_tip_moved_past_is_held():
    """395d7630: the merged fix was already at the tip the next health run judged."""
    stale = _local(workflow=fix_plan.RUNTIME_HEALTH, overtaken="2407c5aaaaaa")
    [decision] = fix_plan.plan([stale], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.HOLD
    assert decision.note.endswith(
        "its red run is at 59a4ef5aa, and it names only acceptance checks: the next "
        "health run judges them at 2407c5aaa"
    )
    assert decision.note == fix_plan.overtaken_note(stale)
    other = _local(overtaken="2407c5aaaaaa")
    assert fix_plan.local_hold(other) is None, "only a health red is held on its checks"


def test_a_local_e2e_red_whose_tip_git_cannot_read_is_still_dispatched():
    """An unknown tip is not a moved one: holding it would hold it forever."""
    assert not fix_plan.is_stale_local(_local(tip=""))
    [decision] = fix_plan.plan([_local(tip="")], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.DISPATCH


def test_a_missing_tier_in_many_projects_is_one_fixer_each_not_one_upstream_session():
    """Each project writes its own tier: the shared signature names no vendored test, so
    the fold that sends one shared vendored red to devkit must not take it."""
    missing = (fix_plan_e2e.MISSING,)
    reds = [_local(project=name, signature=missing) for name in ("carameli", "roguelike")]
    decisions = fix_plan.plan(reds, "v0-11-23", PREFIXES)
    assert [(d.action, d.failures[0].project) for d in decisions] == [
        (fix_plan.DISPATCH, "carameli"),
        (fix_plan.DISPATCH, "roguelike"),
    ]


def test_owed_dashboard_tests_in_many_adoptions_are_one_fixer_each_not_one_upstream_session():
    """The v0.11.116 adoption turned `[dashboard] enabled` on in five consumers, each red
    on the vendored dashboard gate: byte-identical, yet only each project's own tests can
    turn it green, so the shared-vendored fold must not send it to devkit."""
    owed = tuple(sorted(fix_plan.OWED_TESTS))
    reds = [
        failure(
            project=name, number=n, head="agent/auto/devkit-upgrade-v0-11-116-1204", signature=owed
        )
        for n, name in ((81, "d2-trader"), (140, "data-lake"))
    ]
    decisions = fix_plan.plan(reds, "v0.11.116", PREFIXES)
    assert [(d.action, d.failures[0].project) for d in decisions] == [
        (fix_plan.DISPATCH, "d2-trader"),
        (fix_plan.DISPATCH, "data-lake"),
    ]


def test_owing_tests_is_every_id_being_owed_a_conflict_aside():
    for owed in fix_plan.OWED_TESTS:
        assert fix_plan.owes_its_own_tests((owed,))
        assert fix_plan.owes_its_own_tests((owed, fix_plan.CONFLICT))
        assert not fix_plan.owes_its_own_tests((owed, VENDORED_SIG[0]))
    assert fix_plan.owes_its_own_tests(tuple(sorted(fix_plan.OWED_TESTS)))
    assert not fix_plan.owes_its_own_tests((fix_plan.CONFLICT,))


def test_an_unlisted_script_is_owed_by_its_project():
    """The scripts gate turns on in every served project on the same adoption, so it is
    as shared as the dashboard gate, and as much each project's own to clear."""
    gate = "scripts/hooks/tests/test_script_index.py::test_this_repo_lists_every_script"
    assert gate in fix_plan.OWED_TESTS
    assert not fix_plan.owes_its_own_tests(())


def test_folds_upstream_takes_a_shared_vendored_red_but_not_owed_tests():
    assert fix_plan.folds_upstream(VENDORED_SIG, ["carameli", "roguelike"])
    assert not fix_plan.folds_upstream(VENDORED_SIG, ["carameli", "carameli"])
    assert not fix_plan.folds_upstream(("tests/test_x.py::test_y",), ["carameli", "roguelike"])
    owed = tuple(sorted(fix_plan.OWED_TESTS))
    assert not fix_plan.folds_upstream(owed, ["d2-trader", "data-lake"])


def test_a_local_e2e_red_against_a_red_gate_waits_for_the_gates_fixer():
    """The gate's red is on the same commit; its fixer goes alone, as for a nightly."""
    gate = failure(kind=fix_plan.BRANCH, number=0, head="", workflow="PR Gate", url="u")
    decisions = fix_plan.plan([gate, _local()], "v0-11-23", PREFIXES)
    actions = {d.failures[0].kind: d.action for d in decisions}
    assert actions == {fix_plan.BRANCH: fix_plan.DISPATCH, fix_plan.LOCAL: fix_plan.HOLD}


def test_the_tip_note_names_both_commits_and_what_the_pass_does():
    note = fix_plan.tip_note(_nightly(), "re-running it there")
    assert note.endswith(
        "its red run is at 59a4ef5aa, origin/main at b31b60cbb: re-running it there"
    )
    assert "at an older commit," in fix_plan.tip_note(_nightly(sha=""), "x")


def _lost(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "head": "agent/x",
        "signature": (f"Tests / {fix_plan.NO_RUNNER}",),
        "lost_runs": ("37364441127",),
    }
    return failure(**(base | fields))


def test_a_gate_whose_red_jobs_never_got_a_runner_is_re_run_not_fixed():
    """c354f451, 27327483: roguelike's and social-scraper's gates lost every red job to
    "not acquired by Runner", and the pass sent a fixer at each -- at no log at all."""
    for lost in (_lost(), _lost(kind=fix_plan.BRANCH, number=0, head=""), _lost(attempt=2)):
        # Unlike an unstarted job the annotation names nothing in the code, so a second
        # attempt lost the same way is still re-run, not sent a fixer.
        [decision] = fix_plan.plan([lost], "v0-11-23", PREFIXES)
        assert decision.action == fix_plan.RERUN, lost.kind
        assert decision.note.endswith("GitHub never gave its red jobs a runner: re-running them")
        assert f"Tests / {fix_plan.NO_RUNNER}" in decision.note
        assert fix_plan.runner_rerun(lost) == decision
    assert fix_plan.runner_rerun(failure(head="agent/x", signature=("tests/t.py::a",))) is None


def test_a_lost_runner_under_a_red_base_or_a_conflict_is_not_re_run():
    """Under a red base the re-run would only say the base's red, so the hold stands;
    a conflict has no merge ref to run against, so the resolver still goes."""
    red_base = failure(kind=fix_plan.BRANCH, number=0, head="", signature=("Tests / Pytest",))
    decisions = fix_plan.plan([_lost(), red_base], "v0-11-23", PREFIXES)
    assert {d.failures[0].kind: d.action for d in decisions}[fix_plan.PR] == fix_plan.HOLD
    conflicted = _lost(signature=(fix_plan.CONFLICT,))
    assert fix_plan.plan([conflicted], "v0-11-23", PREFIXES)[0].action == fix_plan.RESOLVE


BILLED = (f"Lint / {fix_plan.NO_BILLING}", f"Tests / {fix_plan.NO_BILLING}")


def test_a_gate_refused_over_billing_is_skipped_as_a_persons_step_at_any_attempt():
    """productivity-tracker #3, social-scraper #108: GitHub started no job, "recent
    account payments have failed", and a devkit fixer was sent at it. A re-run is
    refused the same way, so neither a re-run nor a session goes."""
    assert fix_plan.is_billing_refused(BILLED)
    assert not fix_plan.is_billing_refused((*BILLED, "tests/t.py::a"))
    assert not fix_plan.is_billing_refused(())
    for refused in (
        failure(head="agent/x", signature=BILLED, run_id="1", attempt=1),
        failure(head="agent/x", signature=BILLED, run_id="1", attempt=2),
        failure(kind=fix_plan.BRANCH, number=0, head="", signature=BILLED),
    ):
        [decision] = fix_plan.plan([refused], "v0-11-23", PREFIXES)
        assert decision.action == fix_plan.SKIP, refused.kind
        assert decision.note == fix_plan.billing_note(refused)
        assert decision.note.endswith(
            f"over the account's billing -- {fix_plan.harness_triage.PERSON_STEP} "
            f"{fix_plan.BILLING_STEP}"
        )


def test_a_base_refused_over_billing_holds_no_pr_behind_it():
    """Its PRs are refused alike, and each is skipped on its own signature; one with a
    failure of its own still goes."""
    decisions = fix_plan.plan(
        [red_main(project="carameli", signature=BILLED), failure(number=1, head="agent/a")],
        "v0-11-23",
        PREFIXES,
    )
    assert actions(decisions) == [
        (fix_plan.SKIP, ["carameli#0"]),
        (fix_plan.DISPATCH, ["carameli#1"]),
    ]


def test_a_nightly_with_a_run_going_at_the_tip_waits_for_that_run():
    [decision] = fix_plan.plan([_nightly(tip_running=True)], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.HOLD
    assert decision.note.endswith("a run at the tip is in progress")


def test_a_nightly_against_a_red_base_is_held_for_the_base_not_re_run():
    decisions = fix_plan.plan(
        [red_main(project="ibkr_trader", signature=("tests/t.py::a",)), _nightly()],
        "v0-11-23",
        PREFIXES,
    )
    assert actions(decisions) == [
        (fix_plan.HOLD, ["ibkr_trader#69"]),
        (fix_plan.DISPATCH, ["ibkr_trader#0"]),
    ]


def test_a_release_commits_red_base_holds_nothing():
    """That red is skipped out loud, and a skipped base must not hold the PRs behind it."""
    decisions = fix_plan.plan(
        [red_main(project="carameli"), failure(number=1, head="agent/a")], "v0-11-23", PREFIXES
    )
    assert actions(decisions) == [
        (fix_plan.SKIP, ["carameli#0"]),
        (fix_plan.DISPATCH, ["carameli#1"]),
    ]


# --- the ledger ages, and a blocked report never does -------------------------------


def test_the_held_note_names_the_base_and_the_project():
    note = fix_plan.held_note(failure(project="roguelike", base="master"))
    assert note.startswith("held: origin/master is red in roguelike")
    assert note.endswith("re-read once it is green")


def test_a_job_log_line_is_read_past_its_prefix_and_colour():
    """`gh run view --log-failed` prefixes every line with `job<TAB>step<TAB>timestamp`,
    and every pattern here is anchored at the line start."""
    log = (
        "Tests\tpytest\t2026-09-19T10:00:00.1Z FAILED tests/test_a.py::test_b - boom\n"
        "Web\tvitest\t2026-09-19T10:00:00.1Z \x1b[31m FAIL \x1b[39m src/a.test.ts > s > c\n"
        " FAIL  src/b.spec.jsx\n"
    )
    assert fix_plan.signature_from_logs([log]) == (
        "src/a.test.ts > s > c",
        "src/b.spec.jsx",
        "tests/test_a.py::test_b",
    )


def test_a_vitest_entry_names_its_file():
    assert fix_plan.entry_path("src/a.test.ts > suite > case") == "src/a.test.ts"
    assert fix_plan.entry_path("tests/test_a.py::test_b") == "tests/test_a.py"


def test_a_fixture_failure_is_signed_by_its_test():
    """pytest prints a fixture failure as `ERROR`, so a run with no other failure named
    nothing and every project's read the same."""
    log = (
        "ERROR tests/test_a.py::test_x - RuntimeError: DATABASE_URL is not set\n"
        "ERROR tests/test_b.py - ImportError: no module\n"
        "FAILED tests/test_c.py::test_y - assert 1 == 2\n"
    )
    assert fix_plan.signature_from_logs([log]) == (
        "tests/test_a.py::test_x",
        "tests/test_b.py",
        "tests/test_c.py::test_y",
    )


def test_a_log_line_that_merely_says_error_is_no_test():
    log = "ERROR: could not connect\nERROR Connection refused\nERROR 500 at /api\n"
    assert fix_plan.signature_from_logs([log]) == ()


def test_a_medium_tier_red_is_named_for_its_tier_and_gets_a_fixer():
    medium = _local(workflow=fix_plan.MEDIUM_TIER)
    assert fix_plan.name_of(medium) == "origin/main (medium tier)"
    assert fix_plan.local_name(_local()) == "local e2e"
    [decision] = fix_plan.plan([medium], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.DISPATCH
    assert decision.note.startswith("Medium Tier failing on origin/main on this machine: ")


def test_a_medium_tier_red_the_tip_has_moved_past_is_held_like_a_local_one():
    stale = _local(workflow=fix_plan.MEDIUM_TIER, tip="ffffffffffff")
    [decision] = fix_plan.plan([stale], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.HOLD
    assert "the next scheduled local run re-tests the tip" in decision.note


def test_a_stale_medium_tier_red_the_disk_floor_holds_says_so_not_a_re_test():
    """52d87dcd: the hold said "the next scheduled local run re-tests the tip" for three
    days while the disk floor held every run, and the stall filed off it said the same."""
    held = _local(
        workflow=fix_plan.MEDIUM_TIER, tip="ffffffffffff", retest_held=fix_plan.RETEST_HELD_FOR_DISK
    )
    [decision] = fix_plan.plan([held], "v0-11-23", PREFIXES)
    assert decision.action == fix_plan.HOLD
    assert decision.note.endswith(fix_plan.RETEST_HELD_FOR_DISK)
    assert fix_plan.STALE_LOCAL_WHY not in decision.note
    assert not any(ch.isdigit() for ch in fix_plan.RETEST_HELD_FOR_DISK), "a stable ledger key"
