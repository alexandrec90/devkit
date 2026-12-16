"""Tests for `scripts/precommit/run_push_gate.py`, the `devkit-push-gate` hook.

The hook is part of the PR gate run locally at the pre-push stage, so what it has to get
right is ordering, stopping, and skipping: lint before anything it could rewrite, the
first failure ending the run with its exit code, and a project that lacks a step's file
told so rather than failed. The steps are exercised through an injected runner where the
shape is the point, and once as a real subprocess where the point is that pre-commit could
run it.

Whether those steps still cover the gate they were copied from is a different question,
and a hardcoded list here cannot answer it: `tests/test_gate_parity.py` reads
`.github/workflows/pr-gate.yml` and holds every difference to a written reason.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

gate = load_script("scripts/precommit/run_push_gate.py")


def completed(argv, returncode=0):
    return subprocess.CompletedProcess(argv, returncode, stdout="", stderr="")


class FakeRunner:
    """Records every command and answers each step's exit code by its first argument."""

    def __init__(self, exits=None):
        self.exits = exits or {}
        self.calls: list[list[str]] = []
        # `None` is recorded as itself, not flattened to `{}`: a step spawned with no
        # `env` inherits git's variables, which is the whole defect, and an empty dict
        # would let the regression test below pass against it.
        self.envs: list[dict[str, str] | None] = []

    def __call__(self, argv, *, cwd, check, env=None):
        self.calls.append(list(argv))
        self.envs.append(None if env is None else dict(env))
        return completed(argv, self.exits.get(argv[1], 0))


class WritesALog(FakeRunner):
    """A wrapper that writes its artifact under `logs/` before it fails."""

    def __call__(self, argv, *, cwd, check, env=None):
        (Path(cwd) / "logs").mkdir(exist_ok=True)
        (Path(cwd) / "logs" / "lint-failures.log").write_text("x\n", encoding="utf-8")
        return super().__call__(argv, cwd=cwd, check=check, env=env)


def project(root: Path, *files: str) -> Path:
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    return root


def test_lint_runs_first_because_it_auto_fixes():
    """Lint first, then the suite, then the vendored tier, then the POSIX rehearsal.

    Two positions are load-bearing and the rest is free. `lint-all.py` rewrites files, so
    a step that ran before it would report clean on what it repaired. The rehearsal runs
    *after* the suite because it is the same tests under a faked platform: a real failure
    reported as a platform assumption is the more expensive of the two orders to read.
    The two test tiers between them are free -- this used to claim their order was
    `.github/workflows/pr-gate.yml`'s and was simply wrong (CI runs the vendored tier
    first), which nothing caught because the literals below are hardcoded and no test here
    opens the workflow. `tests/test_gate_parity.py` is the one that does; the shape check
    stays here.
    """
    assert all(isinstance(step, gate.Step) for step in gate.STEPS)
    assert [step.name for step in gate.STEPS] == [
        "lint",
        "tests",
        "hook tests",
        "posix rehearsal",
    ]
    assert gate.STEPS[0].argv == ("scripts/lint-all.py",)
    assert gate.STEPS[1].argv == ("scripts/run-tests.py",)
    assert "pytest" in gate.STEPS[2].argv and "scripts/hooks/tests/" in gate.STEPS[2].argv
    assert gate.STEPS[3].argv == ("scripts/posix-rehearsal.py",)


def test_the_rehearsal_is_skipped_by_a_project_that_does_not_ship_it(tmp_path):
    """It is devkit-only: not in `sync-devkit.py`'s MANIFEST, so a consuming project has
    no such file and must not have its push refused over one."""
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py")
    planned = {step.name: command for step, command in gate.plan(root)}
    assert planned["posix rehearsal"] is None


def test_every_step_runs_when_the_project_has_every_file(tmp_path, monkeypatch):
    root = project(
        tmp_path,
        "scripts/lint-all.py",
        "scripts/run-tests.py",
        "scripts/hooks/tests/test_x.py",
        "scripts/posix-rehearsal.py",
    )
    # Pinned rather than probed: the hook tier's step gains `-n auto` on a machine that
    # has xdist, so left to the real probe this asserts a different argv depending on
    # where it runs. The parallel spelling has its own tests at the end of this file.
    monkeypatch.setattr(gate, "parallel_args", lambda _python: [])
    runner = FakeRunner()
    assert gate.run_gate(root, runner) == 0
    assert [
        [arg for arg in call[1:] if not arg.startswith(("--basetemp=", "--junit-xml="))]
        for call in runner.calls
    ] == [list(step.argv) for step in gate.STEPS]


def test_the_bare_pytest_step_gets_a_temp_root_of_its_own(tmp_path, monkeypatch):
    """97d20f01: under the machine-wide `pytest-of-<user>`, another session's run holding
    its `pytest-current` link made pytest's exit-time cleanup raise access-denied, and a
    green suite exited 1. The one pytest this file spawns itself gets a directory no other
    run knows about, gone once the step returns; the wrappers pass their own."""
    root = project(
        tmp_path, "scripts/lint-all.py", "scripts/run-tests.py", "scripts/hooks/tests/test_x.py"
    )
    monkeypatch.setattr(gate, "parallel_args", lambda _python: [])
    seen: dict[str, bool] = {}

    class Recording(FakeRunner):
        def __call__(self, argv, **kwargs):
            for arg in argv:
                if arg.startswith("--basetemp="):
                    seen[arg] = Path(arg.split("=", 1)[1]).is_dir()
            return super().__call__(argv, **kwargs)

    runner = Recording()
    assert gate.run_gate(root, runner) == 0
    basetemps = {call[1]: [a for a in call if a.startswith("--basetemp=")] for call in runner.calls}
    assert basetemps["scripts/lint-all.py"] == basetemps["scripts/run-tests.py"] == []
    (flag,) = basetemps["-m"]
    assert seen == {flag: True}  # there while pytest ran
    assert not Path(flag.split("=", 1)[1]).exists()  # and removed after


def test_the_first_failure_ends_the_run_with_its_exit_code(tmp_path, capsys):
    """Stopping is what keeps the artifact honest: `run-tests.py` clears
    `logs/test-failures.log` on a pass, so running the hook tests after a failed suite
    would overwrite the one file the refusal points at."""
    root = project(
        tmp_path, "scripts/lint-all.py", "scripts/run-tests.py", "scripts/hooks/tests/test_x.py"
    )
    runner = FakeRunner({"scripts/run-tests.py": 3})
    assert gate.run_gate(root, runner) == 3
    assert [call[1] for call in runner.calls] == ["scripts/lint-all.py", "scripts/run-tests.py"]
    out = capsys.readouterr().out
    assert "tests failed (exit 3)" in out
    # The bypass is named, so a deliberate WIP push does not reach for --no-verify.
    assert f"SKIP={gate.HOOK_ID}" in out


RED_HOOK_TEST = "def test_red():\n    assert False\n"


def _hook_tier(root: Path, monkeypatch) -> Path:
    """`root` with one red vendored test, run by this interpreter's real pytest."""
    (root / "scripts" / "hooks" / "tests").mkdir(parents=True)
    (root / "scripts" / "hooks" / "tests" / "test_hook.py").write_text(
        RED_HOOK_TEST, encoding="utf-8"
    )
    monkeypatch.setattr(gate, "interpreter", lambda _root: sys.executable)
    monkeypatch.setattr(gate, "parallel_args", lambda _python: [])
    return root / gate.HOOK_TESTS_ARTIFACT


def test_a_red_hook_tier_leaves_a_report_naming_the_test(tmp_path, monkeypatch, capsys):
    """45259a3b: the step printed to stdout and wrote nothing, unlike the two wrappers
    before it, so homelab's refused v0.11.76 adoption left only timestamps to go on and
    which test failed was unrecoverable."""
    artifact = _hook_tier(tmp_path, monkeypatch)

    assert gate.run_gate(tmp_path, release_prepare="") != 0

    assert "test_red" in artifact.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert f"Fix it from {gate.HOOK_TESTS_ARTIFACT}," in out


def test_a_hook_tier_that_never_reported_leaves_no_older_report_to_read(
    tmp_path, monkeypatch, capsys
):
    """A step can die before pytest writes anything -- `No module named pytest` refused
    productivity-tracker's first push. A green report from the last run must not then be
    what the refusal sends the reader to."""
    artifact = _hook_tier(tmp_path, monkeypatch)
    artifact.parent.mkdir(parents=True)
    artifact.write_text("<testsuites/>", encoding="utf-8")

    assert gate.run_gate(tmp_path, FakeRunner({"-m": 1}), release_prepare="") == 1

    assert not artifact.exists()
    out = capsys.readouterr().out
    assert "output above" in out and f"no {gate.HOOK_TESTS_ARTIFACT}" in out


def test_a_report_the_gate_cannot_clear_does_not_refuse_the_push(tmp_path, monkeypatch):
    """A locked file is pytest's to report. Raising from the clear would fail the gate
    with a traceback about a report, before the step it belongs to has run."""
    artifact = _hook_tier(tmp_path, monkeypatch)
    artifact.mkdir(parents=True)  # unlink raises on a directory, as on a locked file

    assert gate.run_gate(tmp_path, FakeRunner(), release_prepare="") == 0


def test_clearing_touches_only_the_steps_own_report(tmp_path):
    """Nothing on disk is an unchanged answer, and a wrapper's step names no file: its
    artifact is the wrapper's to clear, which is how it survives to be read."""
    (hook_step, wrapper_step) = (gate.STEPS[2], gate.STEPS[1])
    report = tmp_path / gate.HOOK_TESTS_ARTIFACT
    gate.clear_artifact(tmp_path, hook_step)  # nothing there yet
    report.parent.mkdir()
    report.write_text("old", encoding="utf-8")

    gate.clear_artifact(tmp_path, wrapper_step)
    assert report.exists()

    gate.clear_artifact(tmp_path, hook_step)
    assert not report.exists()


def test_a_refusal_only_ever_names_a_report_that_exists(tmp_path):
    hook_step = gate.STEPS[2]
    assert gate.read_from(tmp_path, gate.STEPS[1]) == "the artifact under logs/"
    assert "output above" in gate.read_from(tmp_path, hook_step)

    report = tmp_path / gate.HOOK_TESTS_ARTIFACT
    report.parent.mkdir()
    report.write_text("<testsuites/>", encoding="utf-8")
    assert gate.read_from(tmp_path, hook_step) == gate.HOOK_TESTS_ARTIFACT


def test_a_wrapper_step_still_points_at_the_artifacts_it_writes_itself(tmp_path, capsys):
    """`lint-all.py` and `run-tests.py` are project-owned, so their file names are not
    this gate's to promise."""
    root = project(tmp_path, "scripts/lint-all.py")
    assert gate.run_gate(root, WritesALog({"scripts/lint-all.py": 2}), release_prepare="") == 2
    assert "Fix it from the artifact under logs/," in capsys.readouterr().out


def test_wrote_under_logs_counts_only_what_a_step_wrote_since_it_began(tmp_path):
    assert not gate.wrote_under_logs(tmp_path, 0), "no logs/ at all"
    old = tmp_path / "logs" / "nested" / "old.log"
    old.parent.mkdir(parents=True)
    old.write_text("x", encoding="utf-8")
    os.utime(old, (100, 100))
    assert not gate.wrote_under_logs(tmp_path, 200)
    assert gate.wrote_under_logs(tmp_path, 100), "nested, and at the start itself"


def test_a_wrapper_that_wrote_nothing_sends_the_reader_to_the_output(tmp_path, capsys):
    """ee0a5d2a: `run-tests.py` crashed before its artifact, and the refusal still sent the
    session to "the artifact under logs/", which did not exist."""
    root = project(tmp_path, "scripts/lint-all.py")
    stale = root / "logs" / "old.log"
    stale.parent.mkdir()
    stale.write_text("an earlier run's\n", encoding="utf-8")
    os.utime(stale, (0, 0))
    assert gate.run_gate(root, FakeRunner({"scripts/lint-all.py": 2}), release_prepare="") == 2
    assert "Fix it from the output above (the step wrote nothing under logs/)" in (
        capsys.readouterr().out
    )
    assert gate.run_gate(root, WritesALog({"scripts/lint-all.py": 2}), release_prepare="") == 2
    assert "Fix it from the artifact under logs/," in capsys.readouterr().out


def test_a_gate_run_outside_pre_commit_still_asks_for_the_whole_suite(tmp_path, monkeypatch):
    """`run-tests.py` narrows to the changed paths unless `PRE_COMMIT` or `CI` is set,
    and only pre-commit sets the first. Reproducing a refused release push by calling
    `run_gate` directly printed "clean" over one test file -- a different verdict under
    the gate's name."""
    monkeypatch.delenv(gate.PRE_COMMIT_ENV, raising=False)
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py")
    runner = FakeRunner()

    assert gate.run_gate(root, runner, release_prepare="") == 0

    assert runner.envs and all(env[gate.PRE_COMMIT_ENV] for env in runner.envs)


def test_a_project_without_a_wrapper_skips_that_step_out_loud(tmp_path, capsys):
    """The wrappers are project-owned and a missing one is a documented skip, never a
    refused push -- but a silent skip would be the inert gate engineering.md forbids."""
    root = project(tmp_path, "scripts/lint-all.py")
    runner = FakeRunner()
    assert gate.run_gate(root, runner) == 0
    assert [call[1] for call in runner.calls] == ["scripts/lint-all.py"]
    out = capsys.readouterr().out
    assert "no scripts/run-tests.py in this project -- skipped" in out
    assert "no scripts/hooks/tests in this project -- skipped" in out
    assert "no scripts/posix-rehearsal.py in this project -- skipped" in out


def test_plan_pairs_each_step_with_a_command_or_none(tmp_path):
    root = project(tmp_path, "scripts/run-tests.py")
    planned = dict((step.name, command) for step, command in gate.plan(root))
    assert planned["lint"] is None
    assert planned["hook tests"] is None
    assert planned["tests"][1:] == ["scripts/run-tests.py"]


def test_the_interpreter_is_this_one_when_the_project_has_no_helper_and_no_venv(tmp_path):
    assert gate.interpreter(tmp_path) == sys.executable


def test_a_consumer_with_no_helper_still_gets_its_venvs_pytest(tmp_path, monkeypatch):
    """`project_python.py` is devkit's own and not in the MANIFEST, so no generated
    project ships one. The hook fell back to the pushing interpreter -- a bare workstation
    Python with no pytest -- and refused productivity-tracker's first push on `No module
    named pytest`, after lint and the suite had passed by re-execing into the venv."""
    venv = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")

    def only_the_venv_has_pytest(argv, **_kwargs):
        return completed(argv, 0 if argv[0] == str(venv) else 1)

    monkeypatch.setattr(subprocess, "run", only_the_venv_has_pytest)
    assert gate.interpreter(tmp_path) == str(venv)


def _venv(root: Path) -> Path:
    """Lay down the file `.venv`'s interpreter would be, spelled for this platform."""
    python = gate.venv_python(root)
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    return python


def _no_helper_at_all(root: Path) -> Path:
    """Where a hook shipped without devkit's `project_python.py` would look for it."""
    return root / "absent.py"


def test_with_no_helper_a_hook_interpreter_lacking_pytest_uses_the_projects_venv(tmp_path):
    """8448080a: a freshly generated project vendors no `project_python.py`, so the hook
    tier ran under pre-commit's own interpreter -- `No module named pytest` -- while the
    lint and test wrappers beside it re-ran themselves under `.venv` and passed, and
    `new-project.py --remote` failed its first push. With devkit's own copy missing
    too, the hook still finds the venv itself."""
    python = _venv(tmp_path)
    answer = gate.interpreter(
        tmp_path, bundled=_no_helper_at_all(tmp_path), has_pytest=lambda: False
    )
    assert answer == str(python)


def test_with_no_helper_a_hook_interpreter_with_pytest_stays(tmp_path):
    """CI and an activated shell already have pytest; switching them to a venv that may
    hold other versions would change what the gate tests."""
    _venv(tmp_path)
    answer = gate.interpreter(
        tmp_path, bundled=_no_helper_at_all(tmp_path), has_pytest=lambda: True
    )
    assert answer == sys.executable


def test_with_no_helper_and_no_venv_the_hook_interpreter_is_the_answer(tmp_path):
    """Nothing better exists: the step then fails naming the missing module."""
    answer = gate.interpreter(
        tmp_path, bundled=_no_helper_at_all(tmp_path), has_pytest=lambda: False
    )
    assert answer == sys.executable


def test_the_interpreter_comes_from_the_projects_own_helper(tmp_path):
    """A push from an agent's shell is never from an activated venv; `project_python`
    is what finds the venv's pytest, so the hook has to ask it rather than PATH."""
    helper = tmp_path / "scripts" / "project_python.py"
    helper.parent.mkdir()
    helper.write_text(
        "def interpreter(root, module=''):\n    return f'venv-python-for-{module}'\n",
        encoding="utf-8",
    )
    assert gate.interpreter(tmp_path) == "venv-python-for-pytest"


def test_an_unparsable_helper_falls_back_rather_than_refusing_every_push(tmp_path):
    """A half-written helper answers nothing about the interpreter, so the hook asks
    devkit's copy instead. Only the load-time failures are caught:
    a helper that raises on its own logic is a defect the traceback should show."""
    helper = tmp_path / "scripts" / "project_python.py"
    helper.parent.mkdir()
    helper.write_text("def interpreter(\n", encoding="utf-8")
    assert gate.interpreter(tmp_path) == sys.executable


def test_run_as_pre_commit_would_the_hook_exits_with_the_failing_step(tmp_path):
    """End to end, as a subprocess with the project as cwd -- which is how pre-commit
    invokes a `language: script` hook -- against stub wrappers that exit as told."""
    root = tmp_path / "consumer"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "lint-all.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (root / "scripts" / "run-tests.py").write_text("raise SystemExit(4)\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(gate.__file__)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 4, result.stdout + result.stderr
    assert "push-gate: tests failed (exit 4)" in result.stdout
    assert gate.main.__name__ == "main"


# --- git's own variables never reach a step -----------------------------------


def test_gate_env_drops_the_variables_git_exports_into_a_hook():
    """Each of these overrides a subprocess's `cwd=`, so a fixture building a throwaway
    repo would commit into the repository being pushed instead.

    Driven off the list so the assertion is behavioural -- every name it carries is
    really popped, rather than the first three being popped and the rest decorative.
    What stops the list itself shrinking is the pin below, which this cannot do: a
    name deleted from `LEAKED_GIT_VARS` also disappears from `dirty` here.
    """
    dirty = {name: f"/repo/{name}" for name in gate.LEAKED_GIT_VARS}
    assert gate.gate_env({"PATH": "/usr/bin", **dirty}) == {"PATH": "/usr/bin"}


def test_the_scrub_list_is_pinned_to_every_name_that_redirects_a_repository():
    """The reversion check for the list itself. The first three are the ones that
    actually rewrote a branch; the rest reach the same resolution by another route --
    the object store, the index format, the ceiling git stops searching at -- and a
    list that quietly lost one would still look like a scrub and stop nothing.

    A literal, not a property: this is the one place a deletion has to fail.
    """
    assert gate.LEAKED_GIT_VARS == (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_INDEX_VERSION",
        "GIT_NAMESPACE",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_GRAFT_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
    )


def test_the_scrub_covers_every_name_git_calls_repo_local():
    """The pin above says the list may not shrink; this says it may not fall behind git.
    `git rev-parse --local-env-vars` is the authority on which variables make a git
    command answer for a repository other than its cwd's, and the gate spells that list
    out so it stays stdlib-only -- a copy that cannot rot is the only kind worth having.

    A subset, not an equality: `GIT_CEILING_DIRECTORIES`, `GIT_QUARANTINE_PATH` and
    `GIT_INDEX_VERSION` are scrubbed too and git does not call them repo-local.

    No guard for a machine without git: every fixture in this suite already spawns it,
    so a skip here would only hide the one failure the test is for.
    """
    listed = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True
    ).stdout.split()
    missing = sorted(set(listed) - set(gate.LEAKED_GIT_VARS))
    assert not missing, f"git calls these repo-local and the gate does not scrub them: {missing}"


@pytest.mark.parametrize(
    "bootstrap", ["tests/git_scope_plugin.py", "scripts/hooks/tests/conftest.py"]
)
def test_each_suites_own_bootstrap_drops_the_same_variables(bootstrap):
    """Two layers, because the gate is not the only thing that can run a suite from
    inside a git hook. Each suite clears the same set at import; if the lists diverge,
    the one nobody is looking at is the one that lets a fixture write to the real
    repository."""
    text = (REPO_ROOT / bootstrap).read_text(encoding="utf-8")
    for name in gate.LEAKED_GIT_VARS:
        assert f'"{name}"' in text, f"{bootstrap} does not clear {name}"


def test_a_terminal_push_with_none_of_them_set_is_unchanged():
    """`git push` from a shell exports none of these; the scrub must be a no-op there
    rather than something a developer can tell happened."""
    assert gate.gate_env({"PATH": "/usr/bin"}) == {"PATH": "/usr/bin"}


def test_gate_env_keeps_everything_else_including_other_git_variables():
    """Only the four that redirect a repository are dropped. `GIT_CONFIG_GLOBAL` and the
    author identity are inherited on purpose -- a step that runs git legitimately still
    needs a usable configuration."""
    env = gate.gate_env({"GIT_CONFIG_GLOBAL": "/gc", "GIT_AUTHOR_NAME": "t", "HOME": "/h"})
    assert env == {"GIT_CONFIG_GLOBAL": "/gc", "GIT_AUTHOR_NAME": "t", "HOME": "/h"}


def test_gate_env_reads_the_real_environment_by_default(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/repo/.git")
    monkeypatch.setenv("DEVKIT_MARKER", "kept")
    env = gate.gate_env()
    assert "GIT_DIR" not in env
    assert env["DEVKIT_MARKER"] == "kept"


def test_every_step_is_spawned_with_the_scrubbed_environment(tmp_path, monkeypatch):
    """The regression: a push ran the suite with `GIT_DIR` still set, and the fixtures
    under it rewrote the branch being pushed. Asserted per step, not once -- the scrub is
    only worth having if no step is spawned without it."""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py", "scripts/hooks/tests")
    runner = FakeRunner()
    assert gate.run_gate(root, runner) == 0
    assert len(runner.envs) == len(runner.calls) == 3
    for step, env in zip(runner.calls, runner.envs, strict=True):
        assert env is not None, f"{step[1]} inherits the hook's environment"
        for name in gate.LEAKED_GIT_VARS:
            assert name not in env, f"{step[1]} runs with {name} set, pointing it at the wrong repo"


# --- a release prepare is the one push this gate must not judge ---------------


def test_a_release_branch_is_named_to_the_steps_it_spawns(tmp_path):
    """The collision this exists for: the release bump is red by construction until the
    tag exists, CI is built to merge that one red anyway, and this gate has no PR to read
    that verdict from. It reports the state and lets the test excuse itself."""
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py")
    runner = FakeRunner()
    assert gate.run_gate(root, runner, release_prepare="release/v1.2.3") == 0
    assert runner.envs
    for env in runner.envs:
        assert env[gate.RELEASE_PREPARE_ENV] == "release/v1.2.3"


def test_an_ordinary_push_carries_no_release_marker(tmp_path):
    """The exemption may not leak to a branch that merely fails the same test."""
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py")
    runner = FakeRunner()
    assert gate.run_gate(root, runner, release_prepare="") == 0
    assert runner.envs
    for env in runner.envs:
        assert gate.RELEASE_PREPARE_ENV not in env


def test_an_inherited_marker_does_not_survive_into_an_ordinary_push(tmp_path, monkeypatch):
    """The regression, and it stopped a release rather than merely being untidy.

    On a release branch the gate spawns the suite *with* the marker set, and devkit's own
    suite runs `run_gate`. So the nested run inherited a marker its own `release_prepare`
    never asked for, the test above failed, `run-tests.py` went red, and the push it was
    gating -- the release push -- was refused. The first release this whole exemption
    exists to allow was the one it blocked.

    Read the other way round it is the safety property: a marker in the pushing shell
    must not excuse a guard on a branch the gate did not judge to be a release.
    """
    monkeypatch.setenv(gate.RELEASE_PREPARE_ENV, "release/v9.9.9")
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py")
    runner = FakeRunner()

    assert gate.run_gate(root, runner, release_prepare="") == 0
    assert runner.envs
    for env in runner.envs:
        assert gate.RELEASE_PREPARE_ENV not in env


def test_the_gates_own_answer_still_wins_over_an_inherited_one(tmp_path, monkeypatch):
    """Scrubbed first, then set from this run's branch -- so the marker always names the
    branch being pushed rather than whatever an outer run was cutting."""
    monkeypatch.setenv(gate.RELEASE_PREPARE_ENV, "release/v9.9.9")
    root = project(tmp_path, "scripts/lint-all.py", "scripts/run-tests.py")
    runner = FakeRunner()

    assert gate.run_gate(root, runner, release_prepare="release/v1.2.3") == 0
    for env in runner.envs:
        assert env[gate.RELEASE_PREPARE_ENV] == "release/v1.2.3"


def test_only_a_release_version_branch_counts():
    """`release/v1.2.3` and nothing that merely starts like it -- the marker turns off a
    guard, so the shape that turns it on is exact."""
    matches = gate.RELEASE_BRANCH_RE.fullmatch
    assert matches("release/v0.11.17")
    assert not matches("release/v1.2")
    assert not matches("release/v1.2.3-rc1")
    assert not matches("release/candidate")
    assert not matches("feature/release/v1.2.3")


def test_the_branch_is_read_from_head_of_the_pushed_repo(tmp_path):
    """Read with `cwd` at the repo being pushed, which is the only thing that answers for
    a throwaway worktree the release pipeline cut moments earlier."""
    root = tmp_path
    subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "checkout", "--quiet", "-b", "release/v9.9.9"],
        check=True,
        capture_output=True,
    )

    assert gate.detect_release_branch(root) == "release/v9.9.9"


def test_a_directory_that_is_not_a_checkout_is_not_a_release(tmp_path):
    """`detect_release_branch` runs before any step and must not be the thing that fails
    a push in a project git cannot answer for."""
    assert gate.detect_release_branch(tmp_path) == ""


def test_a_detached_head_is_not_a_release_branch(tmp_path):
    """Every CI runner checks out detached, and `rev-parse --abbrev-ref` answers the
    literal `HEAD` there -- which is why the question is put to `symbolic-ref`. If this
    ever answered a branch, CI would excuse the red it exists to catch."""
    root = tmp_path
    subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
    for args in (
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["commit", "--quiet", "--allow-empty", "-m", "seed"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "checkout", "--quiet", "--detach"], check=True, capture_output=True
    )

    assert gate.detect_release_branch(root) == ""


def _repo_with_tag(root: Path, tag: str = "") -> Path:
    """A checkout on `main` with one commit, optionally tagged."""
    subprocess.run(
        ["git", "init", "--quiet", "-b", "main", str(root)], check=True, capture_output=True
    )
    for args in (
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["commit", "--quiet", "--allow-empty", "-m", "seed"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    if tag:
        subprocess.run(["git", "-C", str(root), "tag", tag], check=True, capture_output=True)
    return root


def _with_fallback(root: Path, ref: str) -> Path:
    source = root / gate.FALLBACK_REF_SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f'FALLBACK_DEVKIT_REF = "{ref}"\n', encoding="utf-8")
    return root


def test_a_bump_on_main_that_has_no_tag_yet_is_a_release_prepare(tmp_path):
    """The window the branch check missed, and it locked the machine out for a day.

    The release PR merges the bump into `main` and the tag is pushed after it. Between
    those two moments every ordinary branch cut from `main` carries a
    `FALLBACK_DEVKIT_REF` naming a tag that does not exist, so
    `test_fallback_devkit_ref_tracks_the_newest_tag` is red on all of them -- and none of
    them is a `release/vX.Y.Z`, so the excuse reached none of them either. v0.11.18 sat
    in that state while its tag was refused by a red release suite, and every push on the
    machine was refused by a test about a release nobody was cutting.
    """
    root = _with_fallback(_repo_with_tag(tmp_path, "v1.2.3"), "v1.2.4")
    assert gate.untagged_bump(root) == "v1.2.4"
    assert "v1.2.4" in gate.detect_release_prepare(root)


def test_a_constant_that_names_the_newest_tag_is_not_a_release_prepare(tmp_path):
    """The ordinary state, on `main` and on every branch cut from it: nothing to excuse,
    so the assertion stays live."""
    root = _with_fallback(_repo_with_tag(tmp_path, "v1.2.3"), "v1.2.3")
    assert gate.untagged_bump(root) == ""
    assert gate.detect_release_prepare(root) == ""


def test_a_stale_constant_still_reads_as_a_release_prepare_and_is_refused_downstream(tmp_path):
    """The widened excuse does not have to tell a bump from a stale constant, and this
    pins that it does not try.

    `untagged_bump` answers on one fact -- the constant names no tag -- which a constant
    left *behind* a later tag never does: `v1.2.3` is tagged, so it reads as ordinary.
    The case that does slip through is a constant naming a tag that never existed, and
    `_nothing_to_compare` in `tests/test_new_project.py` refuses it on the other side by
    re-checking that the constant is strictly ahead of the newest tag. Two independent
    conditions, which is why widening the first one costs nothing.
    """
    root = _with_fallback(_repo_with_tag(tmp_path, "v1.2.3"), "v1.2.3")
    subprocess.run(["git", "-C", str(root), "tag", "v1.3.0"], check=True, capture_output=True)
    assert gate.untagged_bump(root) == "", "a constant behind the newest tag is not a prepare"


def test_a_project_with_no_fallback_constant_is_never_a_release_prepare(tmp_path):
    """Every consumer: no `scripts/new-project.py`, no constant, no such test, nothing to
    excuse. The detector must answer that without touching git."""
    root = _repo_with_tag(tmp_path, "v1.2.3")
    assert gate.untagged_bump(root) == ""
    assert gate.detect_release_prepare(root) == ""


def test_an_untagged_bump_outside_a_checkout_does_not_fail_the_push(tmp_path):
    """`untagged_bump` runs before any step, like `detect_release_branch`, so a directory
    git cannot answer for has to yield "" rather than raise."""
    root = _with_fallback(tmp_path, "v1.2.4")
    assert gate.untagged_bump(root) == ""


def test_the_release_prepare_marker_reaches_the_steps_from_an_untagged_bump(tmp_path):
    """End to end: the state on `main`, not a branch name, is what sets the marker."""
    root = _with_fallback(_repo_with_tag(tmp_path, "v1.2.3"), "v1.2.4")
    project(root, "scripts/lint-all.py", "scripts/run-tests.py")
    runner = FakeRunner()
    assert gate.run_gate(root, runner) == 0
    assert runner.envs
    for env in runner.envs:
        assert "v1.2.4" in env[gate.RELEASE_PREPARE_ENV]


# --- parallel hook-tier run -----------------------------------------------------------


def _probe(returncode):
    """A runner standing in for the xdist probe against the project's interpreter."""
    calls = []

    def runner(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode)

    return runner, calls


def test_the_probe_asks_the_projects_interpreter_not_this_one():
    """The question is whether `interpreter(root)` has xdist -- a different venv, and
    routinely a different Python, from the one running this hook. `find_spec` here would
    answer for the wrong process and could hand `-n` to a pytest that cannot take it."""
    runner, calls = _probe(0)
    assert gate.parallel_args("C:/proj/.venv/python.exe", runner) == ["-n", "auto"]
    assert calls[0][0] == "C:/proj/.venv/python.exe"
    assert "xdist" in calls[0][-1]


def test_a_consumer_without_xdist_keeps_the_serial_hook_run():
    runner, _ = _probe(1)
    assert gate.parallel_args("py", runner) == []


def test_a_probe_that_cannot_even_start_is_not_a_failed_gate():
    """An unspawnable interpreter is a problem the *step* will report properly. Raising
    here would refuse the push from inside an optimisation."""

    def explode(argv, **kwargs):
        raise OSError("no such interpreter")

    assert gate.parallel_args("py", explode) == []


def test_only_the_pytest_step_is_given_workers(tmp_path, monkeypatch):
    """`lint-all.py`, `run-tests.py` and `posix-rehearsal.py` are project-owned wrappers
    that decide for themselves; handing them a pytest flag they never parse is a usage
    error in three scripts this file does not own."""
    for step in gate.STEPS:
        target = tmp_path / step.requires
        target.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(gate, "interpreter", lambda _root: "py")
    monkeypatch.setattr(gate, "parallel_args", lambda _python: ["-n", "auto"])

    commands = {step.name: command for step, command in gate.plan(tmp_path)}
    assert commands[gate.PYTEST_STEP][-2:] == ["-n", "auto"]
    for name, command in commands.items():
        if name != gate.PYTEST_STEP:
            assert "-n" not in command, name
