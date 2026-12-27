"""Tests for `scripts/run-tests.py` — the runner behind the failure artifact.

The contract an agent depends on is not "pytest ran". It is that `logs/test-failures.log`
says exactly what is broken right now: cleared on a pass, so a stale artifact never
sends the next session chasing a failure that is already fixed, and never empty on a
failure, so "the run went red and the artifact says nothing" cannot happen.

`main()` is exercised with `subprocess.run` stubbed rather than by really running
pytest: the point of interest is entirely in what it does with a return code and a
blob of output, and a runner that runs the suite to test the runner recurses.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

run_tests = load_script("scripts/run-tests.py")
fix_plan = load_script("scripts/fix_plan.py")


@pytest.fixture
def artifact(tmp_path, monkeypatch) -> Path:
    """Redirect both the artifact and the root it is reported relative to.

    Both, because `main()` prints `ARTIFACT.relative_to(REPO_ROOT)` — moving only the
    artifact makes that raise a ValueError that has nothing to do with the test.
    """
    path = tmp_path / "logs" / "test-failures.log"
    monkeypatch.setattr(run_tests, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_tests, "ARTIFACT", path)
    # A bare temp root has no git to ask, which is the "run the suite" case; the tests
    # for the targeted default replace this with a changed set of their own.
    monkeypatch.setattr(run_tests, "changed_paths", lambda root, run=None: None)
    # Nor to hash for a resume, whose git calls a stubbed `subprocess.run` would record.
    monkeypatch.setattr(run_tests, "_tree_key", lambda: None)
    for name in run_tests.ONE_RUN_ENV:
        monkeypatch.delenv(name, raising=False)
    return path


def stub_pytest(monkeypatch, returncode: int, stdout: str = "", stderr: str = ""):
    """Replace the pytest subprocess, recording the argv it would have run."""
    seen: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr(run_tests.subprocess, "run", fake_run)
    return seen


FAILING_OUTPUT = """\
collected 3 items

tests/test_a.py .                                                        [ 33%]
tests/test_b.py F                                                        [ 66%]

=================================== FAILURES ===================================
_________________________________ test_b_thing _________________________________
/usr/lib/python3.12/site-packages/pluggy/_hooks.py:1 in call
    raise
tests/test_b.py:4: in test_b_thing
    assert 1 == 2
E   assert 1 == 2
=========================== short test summary info ============================
FAILED tests/test_b.py::test_b_thing - assert 1 == 2
"""


# --- filter_output ------------------------------------------------------------


def test_filter_output_drops_everything_before_the_failures_section():
    kept = run_tests.filter_output(FAILING_OUTPUT)
    assert "collected 3 items" not in kept
    assert "[ 33%]" not in kept
    assert "assert 1 == 2" in kept


def test_filter_output_drops_library_frames():
    """An agent cannot fix a frame inside site-packages, and a long third-party
    traceback hides the one first-party frame that can be fixed."""
    kept = run_tests.filter_output(FAILING_OUTPUT)
    assert "site-packages" not in kept
    assert "tests/test_b.py:4" in kept


def test_filter_output_keeps_the_short_summary_even_with_no_failures_banner():
    """`-q` runs that error during collection print a summary and no FAILURES header."""
    raw = "=========================== short test summary info ===\nERROR tests/test_x.py\n"
    assert "ERROR tests/test_x.py" in run_tests.filter_output(raw)


def test_filter_output_returns_nothing_for_a_clean_run():
    assert run_tests.filter_output("3 passed in 0.4s\n") == ""


# --- cap_failure_blocks -------------------------------------------------------


def test_cap_failure_blocks_leaves_a_short_block_alone():
    text = "_____ test_a _____\nline\nline"
    assert run_tests.cap_failure_blocks(text, limit=10) == text


def test_cap_failure_blocks_truncates_and_says_it_did():
    text = "_____ test_a _____\n" + "\n".join(f"line{i}" for i in range(20))
    capped = run_tests.cap_failure_blocks(text, limit=5)
    assert capped.splitlines()[:5] == ["_____ test_a _____", "line0", "line1", "line2", "line3"]
    assert "21 lines total, truncated" in capped


def test_cap_failure_blocks_caps_each_block_independently():
    """One deep failure must not eat the budget of the other twenty."""
    text = "_____ test_a _____\n" + "a\n" * 20 + "_____ test_b _____\nb"
    capped = run_tests.cap_failure_blocks(text, limit=3)
    assert "_____ test_b _____" in capped
    assert capped.count("truncated") == 1


def test_cap_failure_blocks_is_pure():
    text = "_____ test_a _____\nline"
    run_tests.cap_failure_blocks(text, limit=1)
    assert text == "_____ test_a _____\nline"


def template_runner(monkeypatch) -> types.ModuleType:
    """The template's runner: it has no `{{ }}` (template_refresh lists it), so it loads as-is.

    With no bytecode written: a `__pycache__` beside it would be copied into every
    generated project with the rest of `templates/core/scripts/`.
    """
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    path = REPO_ROOT / "templates" / "core" / "scripts" / "run-tests.py.tmpl"
    loader = importlib.machinery.SourceFileLoader("template_run_tests", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


# 57d473e9's shape: two failures, the first with a long message pytest repeats,
# indented, under its summary entry. The summary rode on the second failure's block, so
# that block's cap cut the second FAILED line, and the fix prompt named one test of two.
TWO_RED = "\n".join(
    [
        "=================================== FAILURES ===================================",
        "_____ test_one _____",
        "E   AssertionError: sets differ",
        "_____ test_two _____",
        "E   AssertionError: offenders",
        "=========================== short test summary info ============================",
        "FAILED tests/test_a.py::test_one - AssertionError: sets differ",
        *[f"  diff line {i}" for i in range(30)],
        "FAILED tests/test_b.py::test_two - AssertionError: offenders",
        "========================= 2 failed, 9 passed in 3.2s ==========================",
    ]
)


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_the_short_summary_keeps_every_failed_line_however_long_a_message_is(runner, monkeypatch):
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    capped = module.cap_failure_blocks(TWO_RED, limit=5)
    ids = [line.split()[1] for line in capped.splitlines() if line.startswith("FAILED ")]
    assert ids == ["tests/test_a.py::test_one", "tests/test_b.py::test_two"]
    kept = [line for line in capped.splitlines() if line.startswith("  diff line")]
    assert len(kept) == module.SUMMARY_LINES_PER_ENTRY
    assert f"  ... ({30 - len(kept)} more lines, truncated)" in capped
    assert capped.splitlines()[-1].startswith("=====")
    assert fix_plan.signature_from_logs([capped]) == tuple(ids)


# What `pytest --durations=0 --tb=short -q -n 2` printed under `PY_COLORS=1`, as a
# scheduled job's `FORCE_COLOR` has it run: the test headers and the summary's banner
# open with an escape sequence, and the durations banner does not (c6e6e061).
ESC = "\x1b"
COLOURED = "\n".join(
    [
        "================================== FAILURES ===================================",
        f"{ESC}[31m{ESC}[1m_______________ test_a _______________{ESC}[0m",
        f"{ESC}[1m{ESC}[31mtest_x.py{ESC}[0m:4: in test_a",
        f"{ESC}[1m{ESC}[31mE   assert 1 == 2{ESC}[0m",
        *[f"captured line {i}" for i in range(30)],
        f"{ESC}[31m{ESC}[1m_______________ test_b _______________{ESC}[0m",
        f"{ESC}[1m{ESC}[31mE   assert 0{ESC}[0m",
        "============================== slowest durations ==============================",
        "0.52s call     test_x.py::test_a",
        f"{ESC}[36m{ESC}[1m=========================== short test summary info ==={ESC}[0m",
        f"{ESC}[31mFAILED{ESC}[0m test_x.py::{ESC}[1mtest_a{ESC}[0m - assert 1 == 2",
        f"{ESC}[31mFAILED{ESC}[0m test_x.py::{ESC}[1mtest_b{ESC}[0m - assert 0",
        f"{ESC}[31m{ESC}[1m2 failed{ESC}[0m{ESC}[31m in 0.89s{ESC}[0m",
    ]
)


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_a_coloured_run_still_names_every_failing_test(runner, monkeypatch):
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    capped = module.cap_failure_blocks(module.filter_output(COLOURED), limit=5)
    assert ESC not in capped
    assert fix_plan.signature_from_logs([capped]) == ("test_x.py::test_a", "test_x.py::test_b")
    # Each test's block is capped on its own, so the second keeps its assertion.
    assert "E   assert 0" in capped
    assert "0.52s call" not in capped


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_plain_removes_colour_codes_and_nothing_else(runner, monkeypatch):
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    assert module.plain(f"{ESC}[31m{ESC}[1mFAILED{ESC}[0m a [x]") == "FAILED a [x]"
    assert module.plain("no codes = here") == "no codes = here"


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_a_coloured_run_that_named_nothing_shows_its_tail_plain(runner, monkeypatch):
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    text = module.unsummarised(f"{ESC}[31mnode down{ESC}[0m\n", 1, ["py", "-m", "pytest"])
    assert text.splitlines()[-1] == "node down"


# --- main ---------------------------------------------------------------------


def test_a_passing_run_clears_the_artifact(artifact, monkeypatch):
    artifact.parent.mkdir(parents=True)
    artifact.write_text("stale failure from an earlier run", encoding="utf-8")
    stub_pytest(monkeypatch, 0, "3 passed\n")

    assert run_tests.main([]) == 0
    assert artifact.read_text(encoding="utf-8") == ""


def test_collecting_nothing_is_not_a_failure(artifact, monkeypatch):
    """`stop.py` calls this with the changed files under tests/. Editing a conftest or
    a support module collects nothing, and reporting that as red blocks the stop with
    "no tests ran" — which no source edit can resolve."""
    stub_pytest(monkeypatch, run_tests.PYTEST_NO_TESTS_COLLECTED, "no tests ran\n")

    assert run_tests.main(["tests/support.py"]) == 0
    assert artifact.read_text(encoding="utf-8") == ""


def test_a_failing_run_writes_the_artifact_with_the_fix_command(artifact, monkeypatch):
    stub_pytest(monkeypatch, 1, FAILING_OUTPUT)

    assert run_tests.main([]) == 1
    body = artifact.read_text(encoding="utf-8")
    assert "# source: scripts/run-tests.py" in body
    assert "--tb=long" in body
    assert "test_b.py::test_b_thing" in body


def test_an_unrecognised_failure_shape_falls_back_to_raw_output(artifact, monkeypatch):
    """Never leave the agent with an empty artifact: if filtering strips everything —
    an internal error, a crashed interpreter — the raw text is better than nothing."""
    stub_pytest(monkeypatch, 2, "", "INTERNALERROR> RecursionError\n")

    assert run_tests.main([]) == 1
    assert "INTERNALERROR" in artifact.read_text(encoding="utf-8")


def test_changed_asks_pytest_for_the_last_failed_subset(artifact, monkeypatch):
    seen = stub_pytest(monkeypatch, 0)
    run_tests.main(["--changed"])
    assert "--last-failed" in seen[0]
    assert ["--last-failed-no-failures", "all"] == seen[0][-2:]


def test_changed_says_it_is_not_the_changed_files(artifact, monkeypatch, capsys):
    """e6929429: a fixer carried `lint-all.py --changed` (the working-tree diff) over to
    this runner, where `--changed` is the last-failed rerun, and read "passed" as its
    changed files tested. So the run says what it was, and the template's says the same."""
    stub_pytest(monkeypatch, 0)
    run_tests.main(["--changed"])
    assert run_tests.LAST_FAILED_NOTE in capsys.readouterr().out
    assert "bare" in run_tests.LAST_FAILED_NOTE
    assert template_runner(monkeypatch).LAST_FAILED_NOTE == run_tests.LAST_FAILED_NOTE


def test_unknown_arguments_are_passed_through_as_pytest_targets(artifact, monkeypatch):
    """The Stop hook passes the changed test files positionally."""
    seen = stub_pytest(monkeypatch, 0)
    run_tests.main(["tests/test_sweep.py", "-k", "reap"])
    assert seen[0][-3:] == ["tests/test_sweep.py", "-k", "reap"]


def test_help_says_it_takes_test_files(capsys):
    """b8b42ded: argparse's own usage line omits what reaches pytest unparsed, and a
    fixer told to pass test files read "[-h] [--changed]" as "accepts no test paths"."""
    with pytest.raises(SystemExit):
        run_tests.main(["--help"])
    assert "[--all | --changed] [--only] [test file or pytest argument ...]" in (
        capsys.readouterr().out
    )


def test_it_runs_pytest_with_this_interpreter(artifact, monkeypatch):
    """A bare `python` takes the machine default, which in a box is not the box's venv."""
    seen = stub_pytest(monkeypatch, 0)
    run_tests.main([])
    assert seen[0][:3] == [run_tests.sys.executable, "-m", "pytest"]


def test_with_basetemp_goes_right_after_the_module_and_keeps_the_rest():
    cmd = ["py", "-m", "pytest", "-q", "tests/test_a.py"]
    assert run_tests.with_basetemp(cmd, "/t/x") == [
        "py",
        "-m",
        "pytest",
        "--basetemp=/t/x",
        "-q",
        "tests/test_a.py",
    ]
    assert cmd == ["py", "-m", "pytest", "-q", "tests/test_a.py"]  # not mutated


def test_every_run_gets_a_temp_root_of_its_own_and_leaves_none(artifact, monkeypatch):
    """97d20f01: under the machine-wide `pytest-of-<user>`, another session's run holding
    its `pytest-current` link made pytest's exit-time cleanup raise access-denied, so a
    green suite exited 1 with no failed test to name."""
    seen: list[Path] = []

    def fake_run(cmd, **_kwargs):
        (flag,) = [a for a in cmd if a.startswith("--basetemp=")]
        seen.append(Path(flag.split("=", 1)[1]))
        assert seen[-1].is_dir()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(run_tests.subprocess, "run", fake_run)
    run_tests.main([])
    run_tests.main([])
    assert len(set(seen)) == 2
    assert not any(path.exists() for path in seen)


def test_the_suite_is_handed_to_workers_when_xdist_is_installed(artifact, monkeypatch):
    """438s serially on this workstation, 109s across eight workers, and the gate runs
    this on every push.

    Reversion check: drop `_parallel_args()` from `main()` and this fails.
    """
    seen = stub_pytest(monkeypatch, 0)
    monkeypatch.setattr(run_tests, "_parallel_args", lambda: ["-n", "auto"])
    run_tests.main([])
    assert seen[0][-2:] == ["-n", "auto"]


def test_the_command_is_unchanged_where_xdist_is_absent(artifact, monkeypatch):
    seen = stub_pytest(monkeypatch, 0)
    monkeypatch.setattr(run_tests, "_parallel_args", list)
    run_tests.main([])
    assert "-n" not in seen[0]


def test_the_changed_subset_still_parallelises(artifact, monkeypatch):
    """`--last-failed` and xdist compose; the flag must not be dropped on that path."""
    seen = stub_pytest(monkeypatch, 0)
    monkeypatch.setattr(run_tests, "_parallel_args", lambda: ["-n", "auto"])
    run_tests.main(["--changed"])
    assert "-n" in seen[0] and "--last-failed" in seen[0]


# --- the default is what changed ----------------------------------------------------


def changed(monkeypatch, tmp_path, *paths: str, tests: tuple[str, ...] = ()):
    """A changed set for the runner to target, and the test files that exist for it."""
    for name in tests:
        (tmp_path / "tests").mkdir(exist_ok=True)
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    monkeypatch.setattr(run_tests, "changed_paths", lambda root, run=None: list(paths))


def test_tests_for_names_a_test_file_by_its_module_and_a_test_by_itself(tmp_path):
    for name in ("test_fix_pass.py", "test_sweep.py"):
        (tmp_path / "tests").mkdir(exist_ok=True)
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    paths = [
        "scripts/fix-pass.py",
        "scripts\\sweep.py",
        "tests/test_sweep.py",
        "scripts/nothing_tested.py",
        "README.md",
        "tests/support.py",
    ]
    assert run_tests.tests_for(paths, tmp_path) == (
        ["tests/test_fix_pass.py", "tests/test_sweep.py"],
        ["scripts/nothing_tested.py", "README.md", "tests/support.py"],
    )


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_a_module_in_a_package_names_its_package_qualified_test(runner, tmp_path, monkeypatch):
    """social-scraper, 2026-10-07: `social_scraper/x/scraper.py` named no test, though
    `tests/test_x_scraper.py` is its test -- a stem two packages share names neither."""
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    (tmp_path / "tests").mkdir()
    for name in ("test_x_scraper.py", "test_reddit_scraper.py", "test_cli.py"):
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    paths = ["app/x/scraper.py", "app/reddit/scraper.py", "app/cli.py", "app/sports/scraper.py"]
    assert module.tests_for(paths, tmp_path) == (
        ["tests/test_x_scraper.py", "tests/test_reddit_scraper.py", "tests/test_cli.py"],
        ["app/sports/scraper.py"],
    )


def test_a_script_template_names_the_scripts_test_and_its_own(tmp_path):
    """A change to `run-tests.py.tmpl` named no test and ran only the contract tests."""
    (tmp_path / "tests").mkdir()
    for name in ("test_run_tests.py", "test_run_tests_template.py"):
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    paths = ["templates/core/scripts/run-tests.py.tmpl", "templates/core/dot-devkit.toml.tmpl"]
    assert run_tests.tests_for(paths, tmp_path) == (
        ["tests/test_run_tests.py", "tests/test_run_tests_template.py"],
        ["templates/core/dot-devkit.toml.tmpl"],
    )


def test_any_template_names_the_generated_tree_tests(tmp_path):
    """#479 reshaped `run-tests.py.tmpl`, ran the tests its name leads to green, and a
    generated project failed `ruff format --check` on arrival: the check over the whole
    generated tree was named by no template."""
    (tmp_path / "tests").mkdir()
    for name in ("test_run_tests.py", "test_generated_tree.py"):
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    paths = [
        "templates/core/scripts/run-tests.py.tmpl",
        "templates/core/dot-devkit.toml.tmpl",
        "templates/core/ruff.toml",
        "scripts/untested.py",
    ]
    assert run_tests.tests_for(paths, tmp_path) == (
        ["tests/test_run_tests.py", run_tests.GENERATED_TREE_TESTS],
        ["scripts/untested.py"],
    )


def test_the_generated_tree_tests_exist():
    """A renamed file would drop out of every template change's run without a word."""
    assert (REPO_ROOT / run_tests.GENERATED_TREE_TESTS).is_file()


def test_a_vendored_script_names_the_vendored_tiers_test(tmp_path):
    """`scripts/log-wrap.py` is tested in `scripts/hooks/tests/test_log_wrap.py`, and a
    run that looked in `tests/` alone ran no test of the change and said so."""
    hooks = tmp_path / "scripts" / "hooks" / "tests"
    hooks.mkdir(parents=True)
    (hooks / "test_log_wrap.py").write_text("", encoding="utf-8")
    (hooks / "test_stop.py").write_text("", encoding="utf-8")
    paths = ["scripts/log-wrap.py", "scripts/hooks/tests/test_stop.py", "scripts/hooks/x.py"]
    assert run_tests.tests_for(paths, tmp_path) == (
        ["scripts/hooks/tests/test_log_wrap.py", "scripts/hooks/tests/test_stop.py"],
        ["scripts/hooks/x.py"],
    )


def test_a_template_names_its_stems_test_and_every_test_that_reads_it(tmp_path):
    """77a5f71a: a change to `templates/core/scripts/run-tests.py.tmpl` alone was
    reported as naming no test, though `tests/test_run_tests.py` loads it -- so only the
    contract tests ran."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_run_tests.py").write_text("", encoding="utf-8")
    (tests / "test_new_project.py").write_text(
        '"ruff.toml.tmpl", "run-tests.py.tmpl"', encoding="utf-8"
    )
    (tests / "test_unrelated.py").write_text('"ruff.toml"', encoding="utf-8")
    hooks = tmp_path / "scripts" / "hooks" / "tests"
    hooks.mkdir(parents=True)
    (hooks / "test_sync_devkit.py").write_text("'pr-gate.yml.tmpl'", encoding="utf-8")
    paths = [
        "templates/core/scripts/run-tests.py.tmpl",
        "templates/core/ruff.toml.tmpl",
        "templates/core/dot-github/workflows/pr-gate.yml.tmpl",
        "templates/core/TODO.md.tmpl",
    ]
    assert run_tests.tests_for(paths, tmp_path) == (
        [
            "tests/test_run_tests.py",
            "tests/test_new_project.py",
            "scripts/hooks/tests/test_sync_devkit.py",
        ],
        ["templates/core/TODO.md.tmpl"],
    )


def test_an_instruction_file_names_the_tests_that_read_it_and_the_budget(tmp_path):
    """869121b0: `.claude/rules/session-scope.md` alone named no test, though
    `test_instruction_budget.py`, `test_session_friction.py` and `test_builtin_ship.py`
    each hold its size or its wording."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_instruction_budget.py").write_text("", encoding="utf-8")
    (tests / "test_session_friction.py").write_text('"session-scope.md"', encoding="utf-8")
    (tests / "test_fix_prompts.py").write_text('"fixer.md", "SKILL.md"', encoding="utf-8")
    paths = [
        ".claude/rules/session-scope.md",
        ".claude/fixer.md",
        "CLAUDE.md",
        ".claude/skills/land/SKILL.md",
    ]
    assert run_tests.tests_for(paths, tmp_path) == (
        [
            "tests/test_instruction_budget.py",
            "tests/test_session_friction.py",
            "tests/test_fix_prompts.py",
        ],
        [".claude/skills/land/SKILL.md"],
    )
    assert run_tests.is_budgeted("scripts/CLAUDE.md")
    assert not run_tests.is_budgeted(".claude/fixer.md")


def test_a_script_covered_by_another_module_names_it(tmp_path):
    """8e2abca7: `scripts/fix_send.py` is tested in `tests/test_fix_pass.py`, and a change
    to it alone named no test and ran only the contract tests."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_fix_pass.py").write_text("", encoding="utf-8")
    (tests / "test_precommit_hooks.py").write_text("", encoding="utf-8")
    (tmp_path / run_tests.COVERED_BY_SOURCE).write_text(
        "COVERED_BY: dict[str, tuple[str, str]] = {\n"
        '    "fix_send.py": ("tests/test_fix_pass.py", "split out of " "fix-pass.py"),\n'
        '    "check_stdlib_only.py": ("tests/test_precommit_hooks.py", "siblings"),\n'
        '    "gone.py": ("tests/test_gone.py", "a module that does not exist"),\n'
        "}\n",
        encoding="utf-8",
    )
    paths = [
        "scripts/fix_send.py",
        "scripts/fix-pass.py",
        "scripts/precommit/check_stdlib_only.py",
        "scripts/gone.py",
    ]
    assert run_tests.tests_for(paths, tmp_path) == (
        ["tests/test_fix_pass.py", "tests/test_precommit_hooks.py"],
        ["scripts/gone.py"],
    )


@pytest.mark.parametrize(
    "source",
    [
        None,
        "COVERED_BY = {",
        "OTHER = {'x.py': ('tests/test_y.py', 'r')}",
        "COVERED_BY = dict(x=1)",
        "COVERED_BY = ['x.py']",
        "COVERED_BY = {'x.py': ()}",
    ],
)
def test_covered_by_is_empty_where_the_contract_cannot_say(tmp_path, source):
    """A project without the contract, or with one this cannot read, still runs."""
    (tmp_path / "tests").mkdir()
    if source is not None:
        (tmp_path / run_tests.COVERED_BY_SOURCE).write_text(source, encoding="utf-8")
    assert run_tests.covered_by(tmp_path) == {}


def test_every_covered_by_entry_in_devkit_names_its_module():
    """The live contract, read as the runner reads it: each script it excuses from a
    `test_<stem>.py` is mapped to the module that covers it."""
    covered = run_tests.covered_by(REPO_ROOT)
    assert covered["fix_send.py"] == "tests/test_fix_pass.py"
    assert run_tests.tests_for(["scripts/fix_send.py"], REPO_ROOT)[0] == ["tests/test_fix_pass.py"]
    assert all((REPO_ROOT / module).is_file() for module in covered.values())


def test_a_data_file_names_the_tests_that_read_it(tmp_path, monkeypatch):
    """817b82a0: a change to `ports.toml` printed "no test named for ports.toml", so
    `test_devkit_ports.py`, which gates it, ran only by hand."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_reader.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        run_tests,
        "READ_BY",
        {"data.toml": ("tests/test_reader.py",), "gone.toml": ("tests/test_gone.py",)},
    )
    assert run_tests.tests_for(["data.toml", "gone.toml", "other.toml"], tmp_path) == (
        ["tests/test_reader.py"],
        ["gone.toml", "other.toml"],
    )


def test_ports_and_the_registry_name_the_test_that_gates_them():
    gate = "tests/test_devkit_ports.py"
    for path in ("ports.toml", "projects.toml"):
        tests, unnamed = run_tests.tests_for([path], REPO_ROOT)
        assert gate in tests and not unnamed, path


def test_the_project_registry_names_the_test_holding_it():
    gate = "tests/test_project_registry.py"
    tests, unnamed = run_tests.tests_for(["projects.toml"], REPO_ROOT)
    assert gate in tests and not unnamed
    assert "workspace.jsonc" not in run_tests.READ_BY, "the workspace file is retired"


def test_every_read_by_entry_names_a_tracked_file_and_existing_tests():
    for path, readers in run_tests.READ_BY.items():
        assert (REPO_ROOT / path).is_file(), f"READ_BY lists {path}, which is gone"
        assert readers, f"READ_BY lists {path} with no test"
        for reader in readers:
            assert reader.startswith("tests/test_") and (REPO_ROOT / reader).is_file(), reader


def test_a_template_of_a_test_is_not_run_as_one(tmp_path):
    """`templates/core/tests/test_smoke.py.tmpl` renders into a test; unrendered it is
    not one, and naming it would hand pytest a file it cannot collect."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_smoke.py.tmpl").write_text("", encoding="utf-8")
    paths = ["tests/test_smoke.py.tmpl", "templates/core/tests/test_smoke.py.tmpl"]
    assert run_tests.tests_for(paths, tmp_path) == ([], paths)


def test_the_template_runner_looks_where_devkits_does():
    template = (REPO_ROOT / "templates/core/scripts/run-tests.py.tmpl").read_text(encoding="utf-8")
    literal = ", ".join(f'"{d}"' for d in run_tests.TEST_DIRS)
    assert f"TEST_DIRS = ({literal})" in template


def test_by_default_only_the_tests_named_by_the_changed_files_run(artifact, monkeypatch, tmp_path):
    """Every agent ran the whole suite by reflex and hit the same harness red, one
    session after another; the gate is CI's, and the default here is what the change
    could have broken."""
    changed(monkeypatch, tmp_path, "scripts/fix_plan.py", "README.md", tests=("test_fix_plan.py",))
    seen = stub_pytest(monkeypatch, 0)
    assert run_tests.main([]) == 0
    assert seen[0][-1] == "tests/test_fix_plan.py"


def test_the_contract_tests_run_with_every_change(artifact, monkeypatch, tmp_path, capsys):
    """54bb72df: #467 added an import to fix-pass.py, ran the tests its files named, and
    went red on test_scheduled_jobs, which reads every module and is named by none."""
    changed(monkeypatch, tmp_path, "README.md", "scripts/untested.py")
    for rel in map(run_tests.target_file, run_tests.CONTRACT_TESTS):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    seen = stub_pytest(monkeypatch, 0)
    assert run_tests.main([]) == 0
    ran = [arg for cmd in seen for arg in cmd if arg in run_tests.CONTRACT_TESTS]
    assert sorted(ran) == sorted(run_tests.CONTRACT_TESTS)
    out = capsys.readouterr().out
    assert "no test named for README.md" in out and "no test named for scripts/untested.py" in out
    assert "the contract tests" in out


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_by_test_root_splits_the_targets_one_list_per_tree(runner, monkeypatch):
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    targets = [
        "tests/test_a.py",
        "scripts/hooks/tests/test_x.py",
        "tests\\test_b.py",
        "scripts\\hooks\\tests\\test_y.py",
    ]
    assert module.by_test_root(targets) == [
        ["tests/test_a.py", "tests\\test_b.py"],
        ["scripts/hooks/tests/test_x.py", "scripts\\hooks\\tests\\test_y.py"],
    ]
    assert module.by_test_root(["other/test_z.py"]) == [["other/test_z.py"]]
    assert module.by_test_root([]) == []


def test_each_test_tree_runs_in_a_pytest_of_its_own(artifact, monkeypatch, tmp_path):
    """659c4f62: social-scraper's `tests/` and `scripts/hooks/tests/` each hold a
    `conftest.py`, pytest imports both as the one module `conftest`, and a run handed both
    trees errored on `from conftest import IsolatedSettings` with no test collected."""
    changed(monkeypatch, tmp_path, "scripts/fix_plan.py", tests=("test_fix_plan.py",))
    hook_test = tmp_path / run_tests.CONTRACT_TESTS[-1]
    hook_test.parent.mkdir(parents=True)
    hook_test.write_text("", encoding="utf-8")
    seen = stub_pytest(monkeypatch, 1, FAILING_OUTPUT)
    monkeypatch.setattr(run_tests, "_parallel_args", list)
    assert run_tests.main([]) == 1
    assert [cmd[-1] for cmd in seen] == ["tests/test_fix_plan.py", run_tests.CONTRACT_TESTS[-1]]
    body = artifact.read_text(encoding="utf-8")
    assert body.count("# source: scripts/run-tests.py") == 2


def test_run_pytest_is_empty_on_a_pass_and_the_artifact_text_on_a_failure(artifact, monkeypatch):
    stub_pytest(monkeypatch, 0, "3 passed\n")
    assert run_tests.run_pytest(["py", "-m", "pytest", "tests/test_a.py"]) == ""
    stub_pytest(monkeypatch, 1, FAILING_OUTPUT)
    text = run_tests.run_pytest(["py", "-m", "pytest", "tests/test_b.py"])
    assert text.startswith("# source: scripts/run-tests.py\n")
    assert "FAILED tests/test_b.py::test_b_thing" in text


# --- durations (6dfc93ab) -----------------------------------------------------
# A session told to balance CI shards by time found only "passed" in the gate's log,
# and ran the whole suite with `--junit-xml` to time it. Every run now prints its
# slowest files, so the gate's log of the suite is the measurement.

TIMED_OUTPUT = """\
..F
=================================== FAILURES ===================================
_____ test_b_thing _____
E   assert 1 == 2
============================= slowest durations ==============================
2.50s call     tests/test_slow.py::test_one
1.00s setup    tests/test_slow.py::test_two
1.75s call     tests/test_b.py::test_b_thing
0.25s teardown tests/test_slow.py::test_two

(12 durations < 0.005s hidden.  Use -vv to show these durations.)
=========================== short test summary info ============================
FAILED tests/test_b.py::test_b_thing - assert 1 == 2
1 failed, 2 passed in 5.50s
"""


@pytest.fixture(params=["devkit", "template"])
def either_runner(request, monkeypatch) -> types.ModuleType:
    """devkit's runner and the template's: the durations half is the same code in both."""
    return run_tests if request.param == "devkit" else template_runner(monkeypatch)


def test_file_durations_sum_every_phase_per_file_slowest_first(either_runner):
    assert either_runner.file_durations(TIMED_OUTPUT) == [
        ("tests/test_slow.py", 3.75),
        ("tests/test_b.py", 1.75),
    ]
    assert either_runner.file_durations("3 passed\n") == []


def test_the_durations_report_names_the_slowest_files_up_to_its_limit(either_runner):
    report = either_runner.durations_report(TIMED_OUTPUT, limit=1)
    assert report[0] == "run-tests: slowest test files, seconds per file (2 timed):"
    assert report[1:] == ["run-tests:       3.75  tests/test_slow.py"]
    assert either_runner.durations_report("3 passed\n") == []


def test_the_durations_section_stays_out_of_the_artifact(either_runner):
    """It prints between the failures and the summary, where the artifact keeps
    everything: a suite's thousand timing lines would bury the failure they follow."""
    kept = either_runner.filter_output(TIMED_OUTPUT)
    assert "slowest durations" not in kept and "test_slow.py" not in kept
    assert "E   assert 1 == 2" in kept
    assert "FAILED tests/test_b.py::test_b_thing - assert 1 == 2" in kept
    banner = "========================== slowest 10 durations ==========================="
    assert either_runner.DURATIONS_BANNER.search(banner)


def test_a_collection_error_keeps_the_exception_that_caused_it(either_runner):
    """2619186f: pytest prints a module it cannot import under ERRORS, not FAILURES, so
    the artifact held `ERROR tests/test_betlog.py` and never the missing package."""
    raw = (
        "==================================== ERRORS ====================================\n"
        "____________________ ERROR collecting tests/test_betlog.py _____________________\n"
        "tests/test_betlog.py:3: in <module>\n"
        "    import pyarrow\n"
        "E   ModuleNotFoundError: No module named 'pyarrow'\n"
        "=========================== short test summary info ============================\n"
        "ERROR tests/test_betlog.py\n"
        "!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
    )
    kept = either_runner.cap_failure_blocks(either_runner.filter_output(raw))
    assert "E   ModuleNotFoundError: No module named 'pyarrow'" in kept
    assert "ERROR tests/test_betlog.py" in kept.splitlines()


def test_every_run_asks_pytest_for_its_durations_and_prints_them_on_a_pass(
    artifact, monkeypatch, capsys
):
    seen = stub_pytest(monkeypatch, 0, TIMED_OUTPUT)
    assert run_tests.main(["--only", "tests/test_slow.py"]) == 0
    assert run_tests.DURATIONS_FLAG in seen[0]
    out = capsys.readouterr().out
    assert "run-tests:       3.75  tests/test_slow.py" in out
    assert "test_slow.py" not in artifact.read_text(encoding="utf-8")


def test_the_templates_runner_asks_for_and_prints_durations_too(tmp_path, monkeypatch, capsys):
    runner = template_runner(monkeypatch)
    seen: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, TIMED_OUTPUT, "")

    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner, "ARTIFACT", tmp_path / "logs" / "test-failures.log")
    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "rerun_in_tree_venv", lambda module, argv: None)
    assert runner.main(["--only", "tests/test_slow.py"]) == 0
    assert runner.DURATIONS_FLAG in seen[0]
    assert "run-tests:       3.75  tests/test_slow.py" in capsys.readouterr().out


# What a parallel run printed when it died before its summary (79bdb858), and the
# serial rerun's report of the same tests.
DIED_OUTPUT = "bringing up nodes...\n\n.[gw0] node down: Not properly terminated\nF"


def stub_runs(monkeypatch, *results: tuple[int, str]):
    """Replace pytest with one `(returncode, stdout)` per call, recording each argv."""
    seen: list[list[str]] = []
    queue = list(results)

    def fake_run(cmd, **_kwargs):
        seen.append(list(cmd))
        code, out = queue.pop(0)
        return subprocess.CompletedProcess(cmd, code, out, "")

    monkeypatch.setattr(run_tests.subprocess, "run", fake_run)
    return seen


def test_a_parallel_run_that_died_unsummarised_is_rerun_serially(artifact, monkeypatch):
    seen = stub_runs(monkeypatch, (1, DIED_OUTPUT), (1, FAILING_OUTPUT))
    text = run_tests.run_pytest(["py", "-m", "pytest", "-n", "3", "tests/test_b.py"])
    assert len(seen) == 2
    assert "-n" not in seen[1] and seen[1][-1] == "tests/test_b.py"
    assert text.startswith(run_tests.SERIAL_NOTE)
    assert "FAILED tests/test_b.py::test_b_thing" in text


def test_a_serial_rerun_that_passes_says_only_the_parallel_run_failed(artifact, monkeypatch):
    stub_runs(monkeypatch, (1, DIED_OUTPUT), (0, "3 passed\n"))
    text = run_tests.run_pytest(["py", "-m", "pytest", "-n", "auto", "tests/test_b.py"])
    assert "serially it passed" in text, "a pass after a crash is still not a green run"


@pytest.mark.parametrize(
    ("cmd", "first"),
    [
        (["py", "-m", "pytest", "-n", "3", "tests/test_b.py"], FAILING_OUTPUT),
        (["py", "-m", "pytest", "tests/test_b.py"], DIED_OUTPUT),
    ],
    ids=["summarised", "already-serial"],
)
def test_no_rerun_when_the_run_summarised_or_was_serial(artifact, monkeypatch, cmd, first):
    seen = stub_runs(monkeypatch, (1, first))
    text = run_tests.run_pytest(cmd)
    assert len(seen) == 1
    assert not text.startswith(run_tests.SERIAL_NOTE)


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_a_run_that_died_unsummarised_names_its_exit_code_and_command(
    artifact, monkeypatch, runner
):
    """4e452240: tvshell's run of two test files and the contract tests said FAILED, and
    the artifact held nothing but progress dots -- not which of the two runs failed, nor
    how it ended."""
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    dots = "".join("." for _ in range(80))

    def died(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 3221225477, dots + "\n", "")

    monkeypatch.setattr(module.subprocess, "run", died)
    text = module.run_pytest(["py", "-m", "pytest", "-q", "tests/test_a.py", "-m", "x or y"])
    assert text.startswith("# source: scripts/run-tests.py\n")
    assert "# pytest exited 3221225477 (not pytest's: " in text
    assert "0xC0000005" in text
    assert "# run: pytest -q tests/test_a.py -m x or y" in text
    assert text.rstrip().endswith(dots)


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_unsummarised_reads_pytest_s_own_codes_and_empty_output(monkeypatch, runner):
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    text = module.unsummarised("", 2, ["py", "-m", "pytest", "tests/test_a.py"])
    assert text.splitlines() == [
        "# pytest exited 2 (interrupted) before reporting any failure",
        "# run: pytest tests/test_a.py",
        "# its last output lines follow; run that command alone to see them all",
        "(no output)",
    ]
    long = "\n".join(f"line {i}" for i in range(100))
    kept = module.unsummarised(long, 1, ["py", "-m", "pytest"]).splitlines()[3:]
    assert kept == [f"line {i}" for i in range(100 - module.UNSUMMARISED_TAIL, 100)]


def test_serial_drops_only_the_worker_count():
    assert run_tests.serial(["py", "-m", "pytest", "-n", "auto", "-k", "x"]) == [
        "py",
        "-m",
        "pytest",
        "-k",
        "x",
    ]
    assert run_tests.serial(["py", "-m", "pytest", "-k", "x"]) is None


@pytest.mark.parametrize("runner", ["devkit", "template"])
def test_run_pytest_reads_utf8_output_whatever_the_locale(artifact, monkeypatch, runner):
    """0f982488: decoded in cp1252, one `0x9d` byte raised in subprocess's reader thread,
    `stdout` came back None, and `None + str` crashed the push gate with no artifact. The
    template's copy carried the same lines into every generated project."""
    module = run_tests if runner == "devkit" else template_runner(monkeypatch)
    # Pinned on the arguments: under `PYTHONUTF8=1`, as this run may be, the locale never
    # decides, so a real child would pass with or without the fix.
    asked = {}

    def lost_stdout(cmd, **kwargs):
        asked.update(kwargs)
        return subprocess.CompletedProcess(cmd, 1, None, "FAILED tests/test_a.py::t\n")

    monkeypatch.setattr(module.subprocess, "run", lost_stdout)
    text = module.run_pytest(["py", "-m", "pytest", "tests/test_a.py"])
    assert asked.get("encoding") == "utf-8" and asked.get("errors") == "replace"
    assert "FAILED tests/test_a.py::t" in text, "a lost stream is empty, not a crash"


def test_explicit_targets_stay_one_run_with_their_options(artifact, monkeypatch):
    seen = stub_pytest(monkeypatch, 0)
    run_tests.main(["tests/test_a.py", "scripts/hooks/tests/test_b.py", "-k", "reap"])
    assert len(seen) == 1
    assert seen[0][-4:] == ["tests/test_a.py", "scripts/hooks/tests/test_b.py", "-k", "reap"]


def hold_contracts(root: Path) -> None:
    """Give `root` every contract test's file, as devkit's checkout has them."""
    for target in run_tests.CONTRACT_TESTS:
        path = root / run_tests.target_file(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")


def test_named_test_files_run_with_the_contract_tests_in_runs_of_their_own(
    artifact, monkeypatch, tmp_path, capsys
):
    """9caa3f5d: a session that named its test files got no contract test, so it ran the
    whole of `scripts/hooks/tests` -- 1,693 tests -- to reach the untested-symbol ratchet,
    which was red. The named files' options stay theirs; each test root is its own run."""
    hold_contracts(tmp_path)
    seen = stub_pytest(monkeypatch, 0)
    monkeypatch.setattr(run_tests, "_parallel_args", list)
    run_tests.main(["tests/test_a.py", "-k", "reap"])
    assert seen[0][-3:] == ["tests/test_a.py", "-k", "reap"]
    rest = [cmd[cmd.index("-q") + 1 :] for cmd in seen[1:]]
    assert [t for run in rest for t in run] == list(run_tests.CONTRACT_TESTS)
    assert all("-k" not in run for run in rest)
    assert run_tests.by_test_root(list(run_tests.CONTRACT_TESTS)) == rest
    assert "--only skips them" in capsys.readouterr().out


def test_only_runs_just_the_named_tests(artifact, monkeypatch, tmp_path):
    hold_contracts(tmp_path)
    seen = stub_pytest(monkeypatch, 0)
    run_tests.main(["--only", "tests/test_a.py"])
    assert len(seen) == 1 and seen[0][-1] == "tests/test_a.py"


def test_a_red_contract_run_fails_a_green_named_run(artifact, monkeypatch, tmp_path):
    hold_contracts(tmp_path)
    seen: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen.append(list(cmd))
        red = run_tests.CONTRACT_TESTS[0] in cmd
        return subprocess.CompletedProcess(cmd, int(red), FAILING_OUTPUT if red else "", "")

    monkeypatch.setattr(run_tests.subprocess, "run", fake_run)
    assert run_tests.main(["tests/test_a.py"]) == 1
    assert "test_b.py::test_b_thing" in artifact.read_text(encoding="utf-8")


def test_contracts_beyond_drops_what_the_targets_already_run(tmp_path):
    hold_contracts(tmp_path)
    every = list(run_tests.CONTRACT_TESTS)
    assert run_tests.contracts_beyond(["tests/test_a.py", "-k", "x"], tmp_path) == every
    hooks = [t for t in every if t.startswith("scripts/hooks/tests/")]
    assert run_tests.contracts_beyond(["tests"], tmp_path) == hooks
    assert run_tests.contracts_beyond(["tests\\"], tmp_path) == hooks
    assert run_tests.contracts_beyond(["tests", "scripts/hooks/tests"], tmp_path) == []
    assert run_tests.contracts_beyond(["."], tmp_path) == []
    node = hooks[0]
    assert node not in run_tests.contracts_beyond([run_tests.target_file(node)], tmp_path)
    assert node not in run_tests.contracts_beyond([node], tmp_path)


def test_explicit_runs_with_no_targets_is_the_one_whole_run(tmp_path):
    hold_contracts(tmp_path)
    assert run_tests.explicit_runs([], tmp_path) == [[]]
    runs = run_tests.explicit_runs(["tests/test_a.py"], tmp_path)
    assert runs[0] == ["tests/test_a.py"] and len(runs) == 3


def test_every_contract_test_listed_exists():
    """A renamed contract test would drop out of every default run without a word -- and so
    would a renamed test a node id names, which pytest reports only as nothing collected."""
    files = [run_tests.target_file(t) for t in run_tests.CONTRACT_TESTS]
    assert [f for f in files if not (REPO_ROOT / f).is_file()] == []
    for target in run_tests.CONTRACT_TESTS:
        path, _, name = target.partition("::")
        if name:
            assert f"def {name}(" in (REPO_ROOT / path).read_text(encoding="utf-8"), target


def test_the_baseline_ratchets_run_with_every_change():
    """1c4eaf1b: #581 went red on a `.devkit-untested.txt` line its own tests had made
    stale, and nothing a session runs short of the push gate said so."""
    named = {run_tests.target_file(t): t for t in run_tests.CONTRACT_TESTS}
    for ratchet in ("test_untested_symbols.py", "test_structure_check.py"):
        assert "::" in named[f"scripts/hooks/tests/{ratchet}"], "the baseline test, not the file"


def test_a_contract_node_id_is_added_unless_its_file_already_runs(tmp_path):
    node = (
        "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test"
    )
    assert run_tests.target_file(node) == "scripts/hooks/tests/test_untested_symbols.py"
    assert run_tests.target_file("tests/test_a.py") == "tests/test_a.py"
    (tmp_path / "scripts/hooks/tests").mkdir(parents=True)
    (tmp_path / run_tests.target_file(node)).write_text("", encoding="utf-8")
    assert node in run_tests.with_contracts(["tests/test_a.py"], tmp_path)
    whole = run_tests.with_contracts([run_tests.target_file(node)], tmp_path)
    assert node not in whole, "the whole file runs it already"


def test_with_contracts_keeps_the_named_tests_first_and_adds_each_once(tmp_path):
    for rel in ("tests/test_a.py", "tests/test_test_contract.py", "tests/test_doc_claims.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    got = run_tests.with_contracts(["tests/test_a.py", "tests/test_doc_claims.py"], tmp_path)
    assert got == ["tests/test_a.py", "tests/test_doc_claims.py", "tests/test_test_contract.py"]


def test_nothing_changed_runs_nothing_and_says_so(artifact, monkeypatch, tmp_path, capsys):
    changed(monkeypatch, tmp_path)
    seen = stub_pytest(monkeypatch, 0)
    artifact.parent.mkdir(parents=True)
    artifact.write_text("stale", encoding="utf-8")
    assert run_tests.main([]) == 0
    assert seen == [] and artifact.read_text(encoding="utf-8") == ""
    assert "--all runs the suite" in capsys.readouterr().out


def test_all_ci_pre_commit_and_explicit_targets_run_the_whole_suite(
    artifact, monkeypatch, tmp_path
):
    """The gate and the push gate mirror it want everything; `--all` is the person's
    spelling of the same, and an explicit target is already a choice."""
    changed(monkeypatch, tmp_path, "scripts/fix_plan.py", tests=("test_fix_plan.py",))
    seen = stub_pytest(monkeypatch, 0)
    monkeypatch.setattr(run_tests, "_parallel_args", list)
    run_tests.main(["--all"])
    monkeypatch.setenv("CI", "true")
    run_tests.main([])
    monkeypatch.delenv("CI")
    monkeypatch.setenv("PRE_COMMIT", "1")
    run_tests.main([])
    monkeypatch.delenv("PRE_COMMIT")
    run_tests.main(["tests/test_sweep.py"])
    # `--all` names the files, since it runs in parts; this tree holds the one.
    whole = "tests/test_fix_plan.py"
    assert [cmd[-1] for cmd in seen] == [whole, "-q", "-q", "tests/test_sweep.py"]


def three_files(monkeypatch, tmp_path) -> list[str]:
    names = ("test_a.py", "test_b.py", "test_c.py")
    changed(monkeypatch, tmp_path, tests=names)
    monkeypatch.setattr(run_tests, "_tree_key", lambda: "same code")
    return [f"tests/{name}" for name in names]


def test_all_goes_on_from_where_a_stopped_run_was(artifact, monkeypatch, tmp_path):
    """4b4b6476: Claude Code killed `run-tests.py --all` for low memory, nothing of it was
    kept, and the session finished the suite as five `--only` shards cut by hand. A red
    part from before the stop still fails the run that finishes, and is in its artifact."""
    files = three_files(monkeypatch, tmp_path)
    ran: list[str] = []
    stopping = True

    def fake_run(cmd, **_kwargs):
        ran.append(cmd[-1])
        if stopping and cmd[-1] == files[1]:
            raise KeyboardInterrupt
        red = cmd[-1] == files[0]
        return subprocess.CompletedProcess(cmd, int(red), FAILING_OUTPUT if red else "", "")

    monkeypatch.setattr(run_tests.subprocess, "run", fake_run)
    with pytest.raises(KeyboardInterrupt):
        run_tests.main(["--all"])
    stopping = False
    ran.clear()
    assert run_tests.main(["--all"]) == 1
    assert ran == files[1:]
    assert "test_b.py::test_b_thing" in artifact.read_text(encoding="utf-8")
    ran.clear()
    run_tests.main(["--all"])
    assert ran == files, "a run that reached its end is not replayed"


def test_each_part_sizes_its_workers_by_the_memory_free_then(artifact, monkeypatch, tmp_path):
    three_files(monkeypatch, tmp_path)
    seen = stub_pytest(monkeypatch, 0)
    sizes = iter(["4", "2", "3"])
    monkeypatch.setattr(run_tests, "_parallel_args", lambda: ["-n", next(sizes)])
    assert run_tests.main(["--all"]) == 0
    assert [cmd[cmd.index("-n") + 1] for cmd in seen] == ["4", "2", "3"]


def test_the_suite_is_one_pytest_where_no_run_is_ever_given_again(artifact, monkeypatch, tmp_path):
    three_files(monkeypatch, tmp_path)
    seen = stub_pytest(monkeypatch, 0)
    for name in run_tests.ONE_RUN_ENV:
        monkeypatch.setenv(name, "1")
        run_tests.main(["--all"])
        monkeypatch.delenv(name)
    assert len(seen) == len(run_tests.ONE_RUN_ENV)
    assert load_script("scripts/tier-pass.py").ENV_FLAG in run_tests.ONE_RUN_ENV


def test_when_git_cannot_say_what_changed_the_suite_runs(artifact, monkeypatch, capsys):
    seen = stub_pytest(monkeypatch, 0)
    monkeypatch.setattr(run_tests, "_parallel_args", list)
    assert run_tests.main([]) == 0
    assert seen[0][-1] == "-q"
    assert "git cannot say what changed" in capsys.readouterr().out


def git_answers(answers: dict[tuple[str, ...], tuple[int, str]]):
    seen: list[tuple[str, ...]] = []

    def run(cmd, **_kwargs):
        args = tuple(cmd[1:])
        seen.append(args)
        code, out = answers.get(args, (1, ""))
        return subprocess.CompletedProcess(cmd, code, out, "")

    return run, seen


def test_changed_paths_is_everything_since_the_branch_left_origins_default(tmp_path):
    run, seen = git_answers(
        {
            ("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"): (
                0,
                "refs/remotes/origin/main\n",
            ),
            ("merge-base", "HEAD", "origin/main"): (0, "abc123\n"),
            ("diff", "--name-only", "abc123"): (0, "scripts/b.py\nscripts/a.py\n"),
            ("ls-files", "--others", "--exclude-standard"): (0, "tests/test_new.py\n"),
        }
    )
    assert run_tests.changed_paths(tmp_path, run) == [
        "scripts/a.py",
        "scripts/b.py",
        "tests/test_new.py",
    ]
    assert seen[0] == ("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")


def test_changed_paths_is_none_without_an_origin_to_compare_against(tmp_path):
    run, _seen = git_answers({})
    assert run_tests.changed_paths(tmp_path, run) is None


def test_the_default_branch_is_origins_head_then_main_or_master(tmp_path):
    run, _seen = git_answers(
        {
            ("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"): (
                0,
                "refs/remotes/origin/trunk\n",
            )
        }
    )
    assert run_tests.default_branch(tmp_path, run) == "trunk"
    run, _seen = git_answers(
        {("rev-parse", "--verify", "--quiet", "refs/remotes/origin/master"): (0, "")}
    )
    assert run_tests.default_branch(tmp_path, run) == "master"
    run, _seen = git_answers({})
    assert run_tests.default_branch(tmp_path, run) == "main"


@pytest.mark.parametrize("in_ci", [True, False])
def test_a_failure_prints_the_artifact_into_a_ci_log_only(
    either_runner, tmp_path, monkeypatch, capsys, in_ci
):
    """`gh run view --log-failed` showed only "details in logs/test-failures.log" (1f45577b):
    in GitHub Actions the artifact's text goes into the log, folded; on a PC it does not."""
    monkeypatch.setattr(either_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(either_runner, "ARTIFACT", tmp_path / "test-failures.log")
    if in_ci:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    assert either_runner._finish(["FAILED tests/test_b.py::test_b_thing - assert 1 == 2"]) == 1
    out = capsys.readouterr().out
    assert ("FAILED tests/test_b.py::test_b_thing" in out) is in_ci
    assert ("::group::test-failures.log" in out) is in_ci
    assert out.rstrip().splitlines()[-1].startswith("run-tests: FAILED")


def test_echo_in_ci_folds_the_file_only_under_github_actions(
    either_runner, tmp_path, monkeypatch, capsys
):
    artifact = tmp_path / "test-failures.log"
    artifact.write_text("FAILED tests/test_b.py::x\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    either_runner.echo_in_ci(artifact)
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    either_runner.echo_in_ci(artifact)
    assert (
        capsys.readouterr().out
        == "::group::test-failures.log\nFAILED tests/test_b.py::x\n::endgroup::\n"
    )


def in_a_tree(runner, tmp_path, monkeypatch, returncode, marked="pytestmark = pytest.mark.local"):
    """`runner` over a bare tree holding `tests/test_a.py`, its pytest ending `returncode`."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text(f"import pytest\n{marked}\n", encoding="utf-8")
    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner, "ARTIFACT", tmp_path / "logs" / "test-failures.log")
    monkeypatch.setattr(runner, "rerun_in_tree_venv", lambda *_: None, raising=False)

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, returncode, "no tests ran\n", "")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    return runner


@pytest.mark.parametrize("named", ["tests/test_a.py", "tests/test_a.py::test_x"])
def test_a_named_test_file_that_ran_nothing_is_not_a_pass(
    named, either_runner, tmp_path, monkeypatch, capsys
):
    """b426d1f1: a file whose every test is `ci_e2e` read "passed, 1 test file(s)"."""
    runner = in_a_tree(either_runner, tmp_path, monkeypatch, 5)
    assert runner.main(["--only", named]) == 1
    text = runner.ARTIFACT.read_text(encoding="utf-8")
    assert f"NO TEST RAN in {named}" in text
    for command in runner.TIERS.values():
        assert f"{command} {named}" in text
    out = capsys.readouterr().out
    assert "passed" not in out and "python scripts/e2e.py tests/test_a.py runs them" in out


def test_a_support_module_that_holds_no_test_stays_a_pass(either_runner):
    assert either_runner.nothing_ran(["tests/support.py", "tests/conftest.py", "-q"]) == ""
    assert either_runner.nothing_ran([]) == ""


def test_a_mixed_file_passes_and_says_which_tests_it_left_out(
    either_runner, tmp_path, monkeypatch, capsys
):
    marked = "@pytest.mark.local\ndef test_x(): pass\ndef test_y(): pass"
    runner = in_a_tree(either_runner, tmp_path, monkeypatch, 0, marked)
    assert runner.main(["--only", "tests/test_a.py"]) == 0
    assert "holds tests marked local, which this run leaves out" in capsys.readouterr().out


def test_tier_notes_read_marks_and_not_mentions_of_them(either_runner, tmp_path):
    (tmp_path / "test_said.py").write_text('assert "@pytest.mark.local" in x\n', encoding="utf-8")
    (tmp_path / "test_named.py").write_text("gui = pytest.mark.local\n", encoding="utf-8")
    named = ["test_said.py", "test_named.py", "gone.py", "-q"]
    assert [line.split()[1] for line in either_runner.tier_notes(named, tmp_path)] == [
        "test_named.py"
    ]
    assert either_runner.tier_notes([*named, "-m", "local"], tmp_path) == []


def test_the_template_names_the_ci_tier_with_its_flag(monkeypatch, tmp_path):
    (tmp_path / "test_a.py").write_text("pytestmark = pytest.mark.ci_e2e\n", encoding="utf-8")
    [note] = template_runner(monkeypatch).tier_notes(["test_a.py"], tmp_path)
    assert "python scripts/e2e.py --ci test_a.py runs them" in note


def test_a_pass_prints_no_artifact_into_a_ci_log(either_runner, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(either_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(either_runner, "ARTIFACT", tmp_path / "test-failures.log")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    assert either_runner._finish([]) == 0
    assert "::group::" not in capsys.readouterr().out
