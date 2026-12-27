"""The generated project's `scripts/run-tests.py`: its `[frontend]` half.

`tests/test_run_tests.py` covers what the template shares with devkit's own runner. This
file covers what only a project has: a vitest tier, which the template's bare run left
untested -- a TypeScript-only change printed "no test named for" every file and ran
nothing, with `[frontend]` switched on (roguelike, bfbdaba6).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

TEMPLATE = REPO_ROOT / "templates" / "core" / "scripts" / "run-tests.py.tmpl"


@pytest.fixture
def runner(monkeypatch) -> types.ModuleType:
    """The template's runner, loaded as-is (it has no `{{ }}`), with no bytecode written:
    a `__pycache__` beside it would be copied into every generated project."""
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    loader = importlib.machinery.SourceFileLoader("template_run_tests", str(TEMPLATE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def project(root: Path, frontend: str | None = 'dir = "."\nsrc = "src/"') -> Path:
    """A generated project's skeleton: the vendored config reader and a `.devkit.toml`."""
    hooks = root / "scripts" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "hooks" / "harness_config.py", hooks)
    if frontend is not None:
        (root / ".devkit.toml").write_text(
            f"[frontend]\nenabled = true\n{frontend}\n", encoding="utf-8"
        )
    return root


def with_vitest(base: Path) -> Path:
    """A `node_modules/.bin/vitest` `shutil.which` finds on any OS: both of npm's shims,
    as npm writes them on Windows. One chosen by `os.name` was missed under the POSIX
    rehearsal, where `which` follows the forced `sys.platform` and `os.name` stays `nt`."""
    bin_dir = base / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    for tool in (bin_dir / "vitest", bin_dir / "vitest.cmd"):
        tool.write_text("", encoding="utf-8")
        tool.chmod(0o755)
    return bin_dir / ("vitest.cmd" if os.name == "nt" else "vitest")


@pytest.fixture
def run_in(runner, tmp_path, monkeypatch):
    """Point the runner at `tmp_path` with a changed set, recording every command."""
    seen: list[list[str]] = []
    answers: dict[str, subprocess.CompletedProcess] = {}

    def fake_run(cmd, **_kwargs):
        seen.append(list(cmd))
        done = answers.get("vitest" if "related" in cmd else "pytest")
        return done or subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner, "ARTIFACT", tmp_path / "logs" / "test-failures.log")
    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    for name in runner.FULL_SUITE_ENV:
        monkeypatch.delenv(name, raising=False)

    def run(*changed: str) -> int:
        monkeypatch.setattr(runner, "changed_paths", lambda root, run=None: list(changed))
        return runner.main([])

    run.seen = seen
    run.answers = answers
    run.contracts = list(runner.CONTRACT_TESTS)
    return run


def test_help_says_it_takes_test_files(runner, capsys):
    """b8b42ded: a fixer told to pass test files read argparse's "[-h] [--changed]" as
    "accepts no test paths"; the template's usage line names them like devkit's does."""
    with pytest.raises(SystemExit):
        runner.main(["--help"])
    assert "[--all | --changed] [--only] [test file or pytest argument ...]" in (
        capsys.readouterr().out
    )


def test_named_test_files_run_with_the_contract_tests(run_in, runner, tmp_path):
    """9caa3f5d: a session that named its test files got no contract test and ran the
    whole vendored tier to reach one. Each test root is its own run, options unbound."""
    for rel in run_in.contracts:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    runner.main(["tests/test_game.py", "-k", "x"])
    named, contracts = run_in.seen
    assert named[-3:] == ["tests/test_game.py", "-k", "x"]
    assert contracts[-len(run_in.contracts) :] == run_in.contracts and "-k" not in contracts
    run_in.seen.clear()
    runner.main(["--only", "tests/test_game.py"])
    assert len(run_in.seen) == 1


def test_contracts_beyond_drops_what_the_targets_already_run(runner, tmp_path):
    for rel in runner.CONTRACT_TESTS:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    every = list(runner.CONTRACT_TESTS)
    assert runner.contracts_beyond(["tests/test_a.py"], tmp_path) == every
    assert runner.contracts_beyond(["scripts/hooks/tests/"], tmp_path) == []
    assert runner.contracts_beyond([every[0]], tmp_path) == every[1:]
    assert runner.explicit_runs([], tmp_path) == [[]]
    assert runner.explicit_runs(["tests/test_a.py"], tmp_path) == [["tests/test_a.py"], every]


def test_frontend_sources_are_the_scripts_under_src(runner):
    changed = ["src/game/map.ts", "src/ui/App.tsx", "src/style.css", "tests/test_x.py", "x.ts"]
    assert runner.frontend_sources(changed, "src/") == ["src/game/map.ts", "src/ui/App.tsx"]
    assert runner.frontend_sources(["frontend\\src\\a.vue"], "frontend/src") == [
        "frontend/src/a.vue"
    ]
    assert runner.frontend_sources(["a.ts", "b.md"], ".") == ["a.ts"]


def test_the_tier_is_read_from_devkit_toml_through_the_vendored_reader(runner, tmp_path):
    assert runner.frontend_tier(project(tmp_path / "on")) == (".", "src/")
    assert runner.frontend_tier(project(tmp_path / "off", frontend=None)) is None
    assert runner.frontend_tier(tmp_path / "no-harness") is None


def test_the_tier_is_read_in_an_interpreter_that_never_imported_the_reader(tmp_path):
    """In a project the runner is the first to load `harness_config`, and `@dataclass`
    dies on a module run by path before it is in `sys.modules` (scripts/CLAUDE.md). The
    suite imports it long before, so only a fresh interpreter can show the difference."""
    root = project(tmp_path)
    probe = (
        "import importlib.machinery as m, sys; from pathlib import Path; "
        f"mod = m.SourceFileLoader('rt', {str(TEMPLATE)!r}).load_module(); "
        f"print(mod.frontend_tier(Path({str(root)!r})))"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", probe], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "('.', 'src/')"


def test_vitest_related_runs_the_trees_own_vitest_on_paths_relative_to_it(runner, tmp_path):
    front = tmp_path / "frontend"
    assert runner.vitest_related(tmp_path, "frontend", ["frontend/src/a.ts"]) is None
    with_vitest(front)
    cmd = runner.vitest_related(tmp_path, "frontend", ["frontend/src/a.ts"])
    assert cmd is not None
    assert Path(cmd[0]).parent == front / "node_modules" / ".bin"
    assert cmd[1:] == [
        "related",
        "--run",
        f"--testTimeout={runner.VITEST_TEST_TIMEOUT_MS}",
        os.path.join("src", "a.ts"),
    ]


def test_a_local_vitest_run_outlasts_a_loaded_machine(runner):
    """bff74201: a 28 ms synchronous test timed out at vitest's default 5 s on a machine
    whose imports took 37 s under parallel jobs. The runner's own run gives a test a
    minute; vitest's default stays the project's and CI's."""
    assert runner.VITEST_TEST_TIMEOUT_MS >= 30_000


def test_a_typescript_change_runs_vitest_related_and_no_pytest(run_in, tmp_path, capsys):
    """bfbdaba6's exact shape: `[frontend]` on at `dir = "."`, only `src/**/*.ts` changed."""
    project(tmp_path)
    with_vitest(tmp_path)
    assert run_in("src/game/map.ts", "src/ui/hud.ts", "README.md") == 0
    [cmd] = run_in.seen
    assert cmd[1:] == [
        "related",
        "--run",
        "--testTimeout=60000",
        os.path.join("src", "game", "map.ts"),
        os.path.join("src", "ui", "hud.ts"),
    ]
    out = capsys.readouterr().out
    assert "vitest related for 2 frontend file(s)" in out
    assert "no test named for README.md" in out and "no test named for src/" not in out


def test_a_failing_vitest_run_is_the_artifact(run_in, tmp_path):
    project(tmp_path)
    with_vitest(tmp_path)
    tail = "\n".join(f"line {i}" for i in range(300)) + "\n FAIL src/game/map.test.ts"
    run_in.answers["vitest"] = subprocess.CompletedProcess([], 1, tail, "")
    assert run_in("src/game/map.ts") == 1
    body = (tmp_path / "logs" / "test-failures.log").read_text(encoding="utf-8")
    assert body.startswith("# source: vitest related")
    assert "FAIL src/game/map.test.ts" in body and "line 100\n" not in body


def test_a_python_and_a_typescript_change_run_both_and_both_failures_are_kept(run_in, tmp_path):
    project(tmp_path)
    with_vitest(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_game.py").write_text("", encoding="utf-8")
    run_in.answers["pytest"] = subprocess.CompletedProcess(
        [], 1, "FAILED tests/test_game.py::t", ""
    )
    run_in.answers["vitest"] = subprocess.CompletedProcess([], 1, "FAIL src/a.test.ts", "")
    assert run_in("app/game.py", "src/a.ts") == 1
    assert [cmd[-1] for cmd in run_in.seen] == ["tests/test_game.py", os.path.join("src", "a.ts")]
    body = (tmp_path / "logs" / "test-failures.log").read_text(encoding="utf-8")
    assert "FAILED tests/test_game.py::t" in body and "FAIL src/a.test.ts" in body


def test_a_tree_that_cannot_be_given_vitest_owes_the_tests_and_files_friction(run_in, tmp_path):
    """ "Nothing to run" for a change nobody tested read as a pass. And the failure once
    told the session to run `npm ci` itself: the hand bootstrap the scope rule ends. It
    now names the harness as the owner and leaves a line for the fix pass."""
    project(tmp_path)
    assert run_in("src/game/map.ts") == 1
    assert run_in.seen == []
    body = (tmp_path / "logs" / "test-failures.log").read_text(encoding="utf-8")
    assert "has no vitest" in body and "Do not install anything by hand" in body
    assert "npm ci" not in body, "never an instruction to provision by hand"
    friction = (tmp_path / "logs" / "friction.md").read_text(encoding="utf-8")
    assert friction == (
        "- run-tests.py: could not install the frontend's vitest (node_modules/.bin)\n"
    )


def test_a_tree_with_no_node_modules_installs_them_and_runs_vitest(
    run_in, runner, tmp_path, monkeypatch
):
    """The runner provisions the tier itself through the vendored toolchain, once."""
    project(tmp_path)
    asked = []

    def install(root, front_dir):
        asked.append((root, front_dir))
        with_vitest(root / front_dir)
        return True

    fake = types.SimpleNamespace(provision_frontend=install)
    monkeypatch.setattr(runner, "vendored_toolchain", lambda: fake)
    assert run_in("src/game/map.ts") == 0
    assert asked == [(tmp_path, ".")]
    [cmd] = run_in.seen
    assert cmd[1] == "related"
    assert not (tmp_path / "logs" / "friction.md").exists()


def test_ci_never_installs_the_frontend(runner, tmp_path, monkeypatch):
    called = []
    fake = types.SimpleNamespace(provision_frontend=lambda *a: called.append(a) or True)
    monkeypatch.setattr(runner, "vendored_toolchain", lambda: fake)
    monkeypatch.setenv("CI", "true")
    assert not runner.provision_frontend(tmp_path, ".")
    assert called == []
    monkeypatch.delenv("CI")
    assert runner.provision_frontend(tmp_path, ".")
    monkeypatch.setattr(runner, "vendored_toolchain", lambda: None)
    assert not runner.provision_frontend(tmp_path, "."), "no vendored installer is a no"


def test_note_friction_appends_and_never_raises(runner, tmp_path):
    runner.note_friction(tmp_path, "one")
    runner.note_friction(tmp_path, "two")
    assert (tmp_path / "logs" / "friction.md").read_text(encoding="utf-8") == "- one\n- two\n"
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "logs").write_text("a file where the directory goes", encoding="utf-8")
    runner.note_friction(blocked, "three")


def test_vendored_toolchain_is_none_in_a_tree_without_one(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    assert runner.vendored_toolchain() is None


def test_with_the_tier_off_a_typescript_change_still_runs_nothing(run_in, tmp_path, capsys):
    project(tmp_path, frontend=None)
    assert run_in("src/game/map.ts") == 0
    assert run_in.seen == []
    assert "nothing to run" in capsys.readouterr().out


def test_an_instruction_file_change_runs_the_vendored_contract_tests(run_in, tmp_path, capsys):
    """roguelike, 2026-10-01: CLAUDE.md names no test, so a targeted run never met the
    500-line contract in `test_repo_contract.py` and main went red in the gate on it."""
    project(tmp_path, frontend=None)
    for rel in ("tests/test_game.py", *run_in.contracts):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    assert run_in("CLAUDE.md", "app/game.py") == 0
    ours, contracts = run_in.seen
    assert ours[-1] == "tests/test_game.py"
    assert contracts[-len(run_in.contracts) :] == run_in.contracts
    out = capsys.readouterr().out
    assert "no test named for CLAUDE.md" in out and "the contract tests" in out


def test_a_data_file_runs_the_tests_that_say_they_read_it(run_in, tmp_path, capsys):
    """a806f1b9: homelab's `tests/test_stack.py` checks every stack file, and a change to
    `stacks/cloud/compose.yaml` alone named no test."""
    tests = tmp_path / "tests"
    tests.mkdir()
    reads = '"""Rules."""\n\n# run-tests: reads stacks/ .env.example\n'
    (tests / "test_stack.py").write_text(reads, encoding="utf-8")
    (tests / "test_other.py").write_text("STACKS = 'stacks/'\n", encoding="utf-8")
    assert run_in("stacks/cloud/compose.yaml") == 0
    (cmd,) = run_in.seen
    assert "tests/test_stack.py" in cmd and "tests/test_other.py" not in cmd
    assert "no test named" not in capsys.readouterr().out


def test_a_file_no_test_reads_says_how_a_test_claims_it(run_in, tmp_path, capsys):
    assert run_in("stacks/cloud/compose.yaml", "README.md") == 0
    out = capsys.readouterr().out
    assert "no test named for stacks/cloud/compose.yaml" in out
    assert out.count("# run-tests: reads <path>") == 1


def test_a_read_path_is_a_file_or_a_directory_ending_in_a_slash(runner):
    text = "# run-tests: reads stacks/ .env.example\n#  run-tests: reads no\n"
    assert runner.declared_reads(text) == ["stacks/", ".env.example"]
    assert runner.is_read("stacks/a/compose.yaml", ["stacks/"])
    assert runner.is_read(".env.example", [".env.example"])
    assert not runner.is_read("stacks-old/compose.yaml", ["stacks/"])
    assert not runner.is_read(".env.example.bak", [".env.example"])


def test_a_module_runs_its_own_test_and_the_tests_that_read_it_once(runner, tmp_path):
    (tmp_path / "tests").mkdir()
    for name in ("test_fleet.py", "test_layout.py"):
        (tmp_path / "tests" / name).write_text("# run-tests: reads app/\n", encoding="utf-8")
    tests, unnamed = runner.tests_for(["app/fleet.py", "app/x.toml"], tmp_path)
    assert tests == ["tests/test_fleet.py", "tests/test_layout.py"] and unnamed == []


def test_the_projects_tests_and_the_vendored_tier_never_share_a_pytest(run_in, tmp_path):
    """659c4f62: both trees hold a top-level `conftest.py`, pytest imports each as the one
    module `conftest`, and social-scraper's every bare run errored with 0 tests on
    `from conftest import IsolatedSettings`. Each failure is kept in the artifact."""
    project(tmp_path, frontend=None)
    for rel in ("tests/test_game.py", "scripts/hooks/tests/test_log_wrap.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    run_in.answers["pytest"] = subprocess.CompletedProcess([], 1, "FAILED x::t", "")
    assert run_in("app/game.py", "scripts/log-wrap.py") == 1
    roots = [{arg.split("/test_")[0] for arg in cmd if "/test_" in arg} for cmd in run_in.seen]
    assert roots == [{"tests"}, {"scripts/hooks/tests"}]
    body = (tmp_path / "logs" / "test-failures.log").read_text(encoding="utf-8")
    assert body.count("# source: scripts/run-tests.py") == 2


def test_the_last_line_counts_every_pytest_run_not_only_the_last(run_in, tmp_path, capsys):
    """33cb783f: the vendored tier's run prints last, so a fixer reading the tail took
    "3 contract files" for the whole run and re-ran its changed tests by hand."""
    project(tmp_path, frontend=None)
    for rel in ("tests/test_game.py", "tests/test_map.py", *run_in.contracts):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    assert run_in("tests/test_game.py", "tests/test_map.py") == 0
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last.startswith(f"run-tests: passed, {2 + len(run_in.contracts)} test file(s)")
    assert "in 2 pytest run(s)" in last


def test_scope_note_names_the_suite_and_ignores_options(runner):
    assert runner.scope_note([[]]) == "the whole suite"
    assert runner.scope_note([["tests/test_a.py::t", "-k", "x"], ["s/test_b.py"]]) == (
        "2 test file(s) in 2 pytest run(s)"
    )


def test_a_contract_test_the_project_does_not_hold_is_skipped(runner, tmp_path):
    held = runner.CONTRACT_TESTS[0]
    (tmp_path / held).parent.mkdir(parents=True)
    (tmp_path / held).write_text("", encoding="utf-8")
    assert runner.with_contracts(["tests/test_a.py", held], tmp_path) == ["tests/test_a.py", held]


def test_every_template_contract_test_is_vendored(runner):
    """A generated project holds only what the MANIFEST ships it; a contract test outside
    it would be skipped in every project without a word."""
    manifest = set(load_script("scripts/sync-devkit.py").MANIFEST)
    assert [t for t in runner.CONTRACT_TESTS if t not in manifest] == []
