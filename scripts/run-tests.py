#!/usr/bin/env python3
"""Run devkit's own test suite and write failures to a parseable artifact.

devkit's copy of the test runner it ships in `templates/core/scripts/`. Same contract
as `lint-all.py`: the agent fixing a failure reads `logs/test-failures.log`, not the
terminal. Each failure block is capped so one broken test cannot flood the artifact
and bury the other twenty.

Scope comes from `pyproject.toml`'s `testpaths = ["tests"]` — devkit's own suite (the
generator, the port registry, the renderer). The vendored tier,
`scripts/hooks/tests/`, is deliberately outside it and runs as its own step: it ships
into every consuming project and must stay separately runnable there.

**The default is the tests named by what changed**, not the suite: every file
changed since the branch left `origin/<default>`, mapped to `tests/test_<stem>.py`
(and, for anything under `templates/`, to `GENERATED_TREE_TESTS` too; a `.tmpl` also
to the tests that spell its name; a script the test contract's `COVERED_BY` lists, to
the module it names; a data file `READ_BY` lists, to the tests that read it), plus
`CONTRACT_TESTS`, which read every module and
so are named by none of them. Named test files run with the contract tests too, unless
`--only` says just these.
The whole suite is CI's, the push gate's (`PRE_COMMIT` is in the environment under
pre-commit) and `--all`'s. Where git cannot say what changed, the suite runs.

`--all` runs in parts. A run stopped midway, as Claude Code stops one when the PC is low
on memory, goes on from the part it reached when the same command is given again
(`suite_parts.py`), as long as no file changed in between.

Usage:
    python scripts/run-tests.py             # the tests for what changed
    python scripts/run-tests.py --all       # the whole suite
    python scripts/run-tests.py --changed   # pytest's last-failed subset
    python scripts/run-tests.py tests/test_a.py tests/test_b.py::test_c   # these, and the contracts
    python scripts/run-tests.py --only tests/test_a.py                    # just these
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ARTIFACT = REPO_ROOT / "logs" / "test-failures.log"
USAGE = "%(prog)s [-h] [--all | --changed] [--only] [test file or pytest argument ...]"
ALL_HELP = "run the whole suite, in parts; given again after a stop, it goes on where it was"
# `--changed` is not `lint-all.py --changed`: a fixer took it for the changed files and
# read "passed" as theirs tested (e6929429), so the run says what it is.
LAST_FAILED_NOTE = (
    "run-tests: --changed reruns the tests that failed last time (every test when none "
    "did), not the files you changed -- run it bare for those"
)

# Where the whole suite is the point: CI, and the push gate that mirrors it (pre-commit
# exports `PRE_COMMIT` into every hook's environment).
FULL_SUITE_ENV = ("CI", "PRE_COMMIT")
# Where a stopped run is never given again in the same tree: those, and the medium tier
# (`tier-pass.RUN_ENV`), which throws its tree away.
ONE_RUN_ENV = (*FULL_SUITE_ENV, "DEVKIT_MEDIUM_TIER")
# What a run of several parts has finished, under `logs/`, until it ends (`suite_parts`).
PROGRESS = "test-progress.json"
# Where a changed module's test is looked for: the project's suite, then the vendored
# tier's beside the scripts it tests. With `tests/` alone, a change to
# `scripts/log-wrap.py` ran no test of it at all.
TEST_DIRS = ("tests", "scripts/hooks/tests")
# A template's suffix. A `.tmpl` of any kind is read by the tests that spell its name;
# without that reading, a change to `ruff.toml.tmpl` or `pr-gate.yml.tmpl` named no test
# but the generated-tree checks.
TEMPLATE_SUFFIX = ".tmpl"
# An instruction file under `.claude/` is read the same way, by the tests that spell its
# file name, and one the instruction budget measures -- a `CLAUDE.md`, a rule -- names
# the budget test too, which reads them all and spells none: an edit to
# `.claude/rules/session-scope.md` named no test, though three hold its wording and its
# size (869121b0).
INSTRUCTION_DIR = ".claude/"
BUDGET_TEST = "tests/test_instruction_budget.py"

# Where a script tested by a module of another name says which: the test contract's
# `COVERED_BY`, script name -> (test module, reason), which that contract holds to a
# module that exists and names the script. Read off the source, never imported, so the
# runner needs no test tree on its path. Without it a change to `scripts/fix_send.py`
# named no test and ran only the contract tests (8e2abca7).
COVERED_BY_SOURCE = "tests/test_test_contract.py"

# A data file the suite holds to invariants, -> the tests that read the live file. No
# name leads there: `ports.toml` is read through `devkit_ports.load(REPO_ROOT)`, so a
# change to it alone named no test and the one that gates it ran only by hand
# (817b82a0). Listed are
# the tests whose assertions are about the file's content, not every test that loads it
# as a fixture; `tests/test_run_tests.py` fails an entry whose file or test is gone.
READ_BY: dict[str, tuple[str, ...]] = {
    "ports.toml": ("tests/test_devkit_ports.py", "tests/test_worktree_port.py"),
    "projects.toml": (
        "tests/test_project_registry.py",
        "tests/test_project_registry_writers.py",
        "tests/test_devkit_ports.py",
        "tests/test_collectors_config.py",
        "tests/test_fleet.py",
        "tests/test_installers.py",
        "tests/test_e2e_pass.py",
        "tests/test_rc_config.py",
    ),
    ".pre-commit-config.yaml": ("tests/test_precommit_hooks.py",),
    ".pre-commit-hooks.yaml": ("tests/test_precommit_hooks.py",),
}

# The checks over a generated project as a whole -- format-clean, for one -- which every
# change under `templates/` names in addition to its own tests.
GENERATED_TREE_TESTS = "tests/test_generated_tree.py"

# Per-failure line cap. Chosen to hold a first-party traceback plus the assertion
# without letting a single deep failure crowd out the rest of the run.
MAX_LINES_PER_FAILURE = 25

# pytest's EXIT_NOTESTSCOLLECTED, which is not a failure of this runner. It matters
# because `stop.py` calls this script with explicit targets (the changed files under
# tests/): editing a helper that holds no tests of its own — a conftest.py, a support
# module — collects nothing, and reporting that as a failure blocks the stop with "no
# tests ran", which no source edit can resolve. A named test file is another matter: see
# `nothing_ran`.
PYTEST_NO_TESTS_COLLECTED = 5

# A test marked for the tier `scripts/e2e.py` runs, which `addopts` deselects here, and
# the command that runs it.
TIER_MARK = re.compile(r"^\s*(?:@|\w+\s*=.*?)?pytest\.mark\.(local)\b", re.M)
TIERS = {"local": "python scripts/e2e.py"}

# The tests that hold every module to a contract -- has a test module, is checked where
# a scheduled job reaches it, registers what it installs, cites paths that exist -- so no
# changed file's name maps to them, and a run of "the tests for what changed" skipped
# exactly the ones a new import or a new script breaks. #467 added an import to
# fix-pass.py, ran its targeted tests green, and needed a second fixer for
# test_scheduled_jobs (54bb72df). About twenty seconds together; a listed file that is
# gone is dropped, and `tests/test_run_tests.py` fails the list when one is.
#
# The two ratchets over every module are named down to the one test that holds each
# baseline, since their files hold minutes of unit tests besides. #581 went red on a
# `.devkit-untested.txt` line its own tests had made stale, which no run short of the
# push gate reported (1c4eaf1b).
#
# Named test files get them too, in runs of their own so the files' options (`-k reap`)
# do not bind to them. A session that named its files got none of them, so it ran the
# whole of `scripts/hooks/tests` to reach the two ratchets -- 1,693 tests, twice in one
# session, the second catching the untested-symbol failure the named run had not
# (9caa3f5d). `--only` is the run of just the named files.
CONTRACT_TESTS = (
    "tests/test_test_contract.py",
    "tests/test_scheduled_jobs.py",
    "tests/test_self_hosting.py",
    "tests/test_doc_claims.py",
    "tests/test_installer_contract.py",
    "tests/test_worktree_tiers_single_source.py",
    "tests/test_dispatch_coherence.py",
    "tests/test_gate_parity.py",
    "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
    "scripts/hooks/tests/test_structure_check.py::test_nothing_is_new_or_worse_than_the_baseline",
    "scripts/hooks/tests/test_repo_contract.py",
)


def target_file(target: str) -> str:
    """The file a pytest target names: itself, or a node id's part before `::`."""
    return target.split("::", 1)[0]


# An SGR escape sequence. A scheduled job runs under `FORCE_COLOR` (log-wrap's
# `child_env`), so pytest colours its output, and a coloured section banner or test
# header opens with one: `startswith("=")` missed the summary's banner, the durations
# section swallowed every line after it, and the medium tier's artifact named no failing
# test while it held the failure's block (c6e6e061).
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def plain(text: str) -> str:
    """`text` with its terminal colour codes removed. Pure."""
    return ANSI_ESCAPE.sub("", text)


def filter_output(raw: str) -> str:
    """Keep the failure sections; drop passing noise and third-party frames.

    Pure, so it is unit-testable without running pytest.
    """
    lines = plain(raw).splitlines()
    keep: list[str] = []
    in_failures = in_durations = False
    for line in lines:
        # `--durations=0` prints between the failures and the summary: what it times
        # is `durations_report`'s, not the artifact's.
        if line.startswith("="):
            in_durations = bool(DURATIONS_BANNER.search(line))
        if in_durations:
            continue
        # ERRORS holds what a test file that would not import raised (2619186f).
        if "= ERRORS =" in line or "= FAILURES =" in line:
            in_failures = True
        if "= short test summary info =" in line:
            in_failures = True
        if in_failures:
            # Library internals are noise: an agent cannot fix a frame inside
            # site-packages, and a long third-party traceback hides the one
            # first-party frame that matters.
            if "site-packages" in line or "/lib/python" in line:
                continue
            keep.append(line)
    return "\n".join(keep).strip()


# What `--durations=0` prints: its banner, and a line per phase of a test that took
# 5 ms or more, `0.52s call     tests/test_x.py::test_y`.
DURATIONS_FLAG = "--durations=0"
DURATIONS_BANNER = re.compile(r"=+ slowest (?:\d+ )?durations =+")
DURATION_LINE = re.compile(
    r"^\s*(?P<secs>\d+(?:\.\d+)?)s\s+(?:setup|call|teardown)\s+(?P<file>[^\s:]+)::", re.M
)
SLOWEST_FILES = 10


def file_durations(raw: str) -> list[tuple[str, float]]:
    """Seconds per test file in a `--durations=0` run's output, slowest first. Pure."""
    totals: dict[str, float] = {}
    for found in DURATION_LINE.finditer(raw):
        totals[found["file"]] = totals.get(found["file"], 0.0) + float(found["secs"])
    return sorted(totals.items(), key=lambda item: (-item[1], item[0]))


def durations_report(raw: str, limit: int = SLOWEST_FILES) -> list[str]:
    """The lines naming a run's slowest test files; none where it timed nothing.

    Printed pass or fail, because a passing run otherwise says only "passed", and a
    session sharding a CI suite by time then measured it by running the whole suite
    itself (6dfc93ab)."""
    ranked = file_durations(raw)
    if not ranked:
        return []
    head = f"run-tests: slowest test files, seconds per file ({len(ranked)} timed):"
    return [head, *(f"run-tests:   {secs:8.2f}  {path}" for path, secs in ranked[:limit])]


SUMMARY_BANNER = "= short test summary info ="

# The short summary is the run's index -- one `FAILED <id>` line per failure, which is
# what `fix_plan.signature_from_logs` builds a fix prompt's test list from -- so it is
# never capped as a block. It used to ride on the last failure's block, and that block's
# cap cut every FAILED line after the first long message (57d473e9: two red, one named).
# Each entry keeps its headline and this many of the lines its message continues on;
# the whole message is in the failure's own block above.
SUMMARY_LINES_PER_ENTRY = 3


def cap_failure_blocks(text: str, limit: int = MAX_LINES_PER_FAILURE) -> str:
    """Truncate each `___ test_name ___` block to `limit` lines, noting the cut, and
    each short-summary entry to its headline plus `SUMMARY_LINES_PER_ENTRY` lines."""
    lines = text.splitlines()
    cut = next((i for i, line in enumerate(lines) if SUMMARY_BANNER in line), len(lines))
    return "\n".join([*_cap_blocks(lines[:cut], limit), *_cap_summary(lines[cut:])])


def _cap_summary(lines: list[str]) -> list[str]:
    """The summary with every entry's headline kept; an indented continuation is capped."""
    out: list[str] = []
    extra = kept = 0
    for line in lines:
        if line and not line[0].isspace():
            out.extend(_more(extra))
            out.append(line)
            extra = kept = 0
        elif kept < SUMMARY_LINES_PER_ENTRY:
            out.append(line)
            kept += 1
        else:
            extra += 1
    return out + _more(extra)


def _more(count: int) -> list[str]:
    return [f"  ... ({count} more lines, truncated)"] if count else []


def _cap_blocks(lines: list[str], limit: int) -> list[str]:
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.startswith("_" * 5) and current:
            blocks.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(current)

    out: list[str] = []
    for block in blocks:
        if len(block) > limit:
            out.extend(block[:limit])
            out.append(f"... ({len(block)} lines total, truncated)")
        else:
            out.extend(block)
    return out


def default_branch(root: Path, run=subprocess.run) -> str:
    """`origin/HEAD`'s branch, else whichever of `main` and `master` origin has, else `main`."""

    def git(*args: str):
        return run(["git", *args], cwd=root, capture_output=True, text=True, check=False)

    head = git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    ref = (head.stdout or "").strip()
    if head.returncode == 0 and ref.startswith("refs/remotes/origin/"):
        return ref.rsplit("/", 1)[1]
    for candidate in ("main", "master"):
        if (
            git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{candidate}").returncode
            == 0
        ):
            return candidate
    return "main"


def changed_paths(root: Path, run=subprocess.run) -> list[str] | None:
    """Every path changed since the branch left origin's default: committed, staged,
    unstaged and untracked. None when git cannot say -- no repository, no origin."""

    def git(*args: str):
        return run(["git", *args], cwd=root, capture_output=True, text=True, check=False)

    base = git("merge-base", "HEAD", f"origin/{default_branch(root, run)}")
    if base.returncode != 0 or not (base.stdout or "").strip():
        return None
    diff = git("diff", "--name-only", base.stdout.strip())
    untracked = git("ls-files", "--others", "--exclude-standard")
    if diff.returncode != 0 or untracked.returncode != 0:
        return None
    seen = (diff.stdout or "").splitlines() + (untracked.stdout or "").splitlines()
    return sorted({line.strip() for line in seen if line.strip()})


def tests_for(paths: list[str], root: Path = REPO_ROOT) -> tuple[list[str], list[str]]:
    """`(test files to run, changed files that name none)`.

    A test file names itself; any other `.py` names `test_<stem>.py` in each of
    `TEST_DIRS` with hyphens read as underscores (`scripts/fix-pass.py` ->
    `tests/test_fix_pass.py`), when that file exists; a `.py.tmpl` names that and
    `test_<stem>_template.py`, and anything under `templates/` names
    `GENERATED_TREE_TESTS`. A `.tmpl`, or an instruction file under `.claude/`, also
    names every test whose source spells its file name, since that is how a test reads
    one, a file the instruction budget measures names `BUDGET_TEST`, a script
    in `COVERED_BY_SOURCE`'s `COVERED_BY` names the module it gives, and a data file in
    `READ_BY` names the tests that read it. Everything
    else -- a document, a workflow, a module with no test of its own -- is reported so
    the caller can see what the run did not cover.
    """
    covered = covered_by(root)
    tests: list[str] = []
    unnamed: list[str] = []
    for path in paths:
        posix = path.replace("\\", "/")
        named = [
            *_named_tests(posix),
            covered.get(posix.rsplit("/", 1)[-1], ""),
            *READ_BY.get(posix, ()),
        ]
        found = [name for name in dict.fromkeys(named) if name and (root / name).is_file()]
        found += [name for name in _reading_tests(posix, root) if name not in found]
        tests.extend(name for name in found if name not in tests)
        if not found:
            unnamed.append(posix)
    return tests, unnamed


def covered_by(root: Path = REPO_ROOT) -> dict[str, str]:
    """Script file name -> the test module `COVERED_BY_SOURCE` says covers it.

    Empty where the file, the `COVERED_BY` assignment or a literal value is missing: a
    project without the contract has nothing to add, and a runner must still run.
    """
    try:
        tree = ast.parse((root / COVERED_BY_SOURCE).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return {}
    for node in tree.body:
        targets: list[ast.expr]
        if isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        else:
            continue
        if value is None or not any(getattr(t, "id", "") == "COVERED_BY" for t in targets):
            continue
        try:
            return {str(name): str(entry[0]) for name, entry in ast.literal_eval(value).items()}
        except (ValueError, TypeError, AttributeError, IndexError, KeyError):
            return {}
    return {}


def _named_tests(posix: str) -> list[str]:
    """The test files the changed file `posix` could name, existing or not."""
    named = _named_by_stem(posix)
    # Any template also names the checks over the generated tree as a whole, which no
    # template's own name leads to: #479 reshaped `run-tests.py.tmpl`, ran its tests
    # green, and a generated project failed `ruff format --check` on arrival.
    if posix.startswith("templates/") and GENERATED_TREE_TESTS not in named:
        named.append(GENERATED_TREE_TESTS)
    return named


def _named_by_stem(posix: str) -> list[str]:
    stem = posix.rsplit("/", 1)[-1]
    if stem.endswith(".py.tmpl"):
        # A template of a script is tested as the script it renders to, and on its own.
        name = stem.removesuffix(".py.tmpl").replace("-", "_")
        return [f"{d}/test_{name}{kind}.py" for d in TEST_DIRS for kind in ("", "_template")]
    if not stem.endswith(".py"):
        return []
    if stem.startswith("test_") and any(posix.startswith(f"{d}/") for d in TEST_DIRS):
        return [posix]
    return [f"{d}/test_{name}.py" for name in _module_names(posix) for d in TEST_DIRS]


def _module_names(posix: str) -> list[str]:
    """`<stem>`, then `<package>_<stem>`: two `scraper.py` in sibling packages are tested
    as `test_x_scraper.py` and `test_reddit_scraper.py`, which the stem alone never named
    (social-scraper, 2026-10-07). Hyphens read as underscores."""
    parts = posix.removesuffix(".py").replace("-", "_").split("/")
    return [parts[-1], *(["_".join(parts[-2:])] if len(parts) > 1 else [])]


def is_budgeted(posix: str) -> bool:
    """Whether the instruction budget measures `posix`: a `CLAUDE.md` or a rule file."""
    name = posix.rsplit("/", 1)[-1]
    rule = posix.startswith(f"{INSTRUCTION_DIR}rules/") and name.endswith(".md")
    return name == "CLAUDE.md" or rule


def _read_by_name(posix: str) -> bool:
    """Whether the tests that spell `posix`'s file name are the ones that read it: a
    template's, or an instruction file's under `.claude/` bar a skill's `SKILL.md`, a
    name every skill shares."""
    name = posix.rsplit("/", 1)[-1]
    if name.endswith(TEMPLATE_SUFFIX):
        return True
    return posix.startswith(INSTRUCTION_DIR) and name.endswith(".md") and name != "SKILL.md"


def _reading_tests(posix: str, root: Path) -> list[str]:
    """The test files under `root` whose source spells the file name of `posix`, a
    template or an instruction file (`_read_by_name`), and the budget test (`is_budgeted`)."""
    found = [BUDGET_TEST] if is_budgeted(posix) else []
    found = [name for name in found if (root / name).is_file()]
    if not _read_by_name(posix):
        return found
    name = posix.rsplit("/", 1)[-1]
    for directory in TEST_DIRS:
        for test in sorted((root / directory).glob("test_*.py")):
            if name in test.read_text(encoding="utf-8", errors="replace"):
                found.append(f"{directory}/{test.name}")
    return found


def contracts_beyond(targets: list[str], root: Path = REPO_ROOT) -> list[str]:
    """Every `CONTRACT_TESTS` target whose file `root` holds and which `targets` does not
    already run: by that node id, by its file, or by a directory holding that file."""
    named = [t.replace("\\", "/").rstrip("/") for t in targets if not t.startswith("-")]

    def runs(contract: str) -> bool:
        path = target_file(contract)
        return any(n in (contract, path, ".", "") or path.startswith(f"{n}/") for n in named)

    return [t for t in CONTRACT_TESTS if not runs(t) and (root / target_file(t)).is_file()]


def with_contracts(tests: list[str], root: Path = REPO_ROOT) -> list[str]:
    """`tests` followed by every `CONTRACT_TESTS` target `contracts_beyond` them."""
    return [*tests, *contracts_beyond(tests, root)]


def explicit_runs(targets: list[str], root: Path = REPO_ROOT) -> list[list[str]]:
    """The pytest runs for targets a caller named: those as one run, since they may carry
    options that bind to them, then the contract tests they do not run, one run per
    `TEST_DIRS` root. No targets is the whole suite, which holds every contract."""
    if not targets:
        return [targets]
    extra = contracts_beyond(targets, root)
    if extra:
        print(f"run-tests: and {len(extra)} contract test(s) besides; --only skips them")
    return [targets, *by_test_root(extra)]


def by_test_root(targets: list[str]) -> list[list[str]]:
    """`targets` split into one list per `TEST_DIRS` root, in first-seen order.

    Each root may hold a top-level `conftest.py`, and pytest's default import mode loads
    every one of them as the single module `conftest`: handed both trees in one process,
    a generated project's `from conftest import IsolatedSettings` resolved against
    `scripts/hooks/tests/conftest.py`, and every run errored with no test collected
    (social-scraper, 659c4f62). One process per root is how the gate runs them anyway.
    """
    roots = sorted(TEST_DIRS, key=len, reverse=True)
    groups: dict[str, list[str]] = {}
    for target in targets:
        posix = target.replace("\\", "/")
        root = next((d for d in roots if posix.startswith(f"{d}/")), "")
        groups.setdefault(root, []).append(target)
    return list(groups.values())


def _reexec(module: str) -> int | None:
    """Re-run this process under the project's virtualenv, or None to carry on here.

    The import is local, and optional, on purpose. This script is copied into generated
    projects and, in the suite, into a bare temp repo holding nothing but itself; a
    module-level import would turn "the interpreter could not be upgraded" into "this
    will not start at all", which is worse than the behaviour it improves on.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import project_python
    except ImportError:
        return None
    return project_python.rerun_in_venv(REPO_ROOT, module, sys.argv)


def _parallel_args() -> list[str]:
    """`-n auto` when xdist is installed, nothing when it is not.

    Imported by path and optional, for the same reason `_reexec` imports
    `project_python` that way: this file is copied into a bare temp repo holding
    nothing but itself, and a module-level import would turn a missing sibling into
    "this will not start at all". A suite that runs serially is the behaviour this
    script had for its whole life; a suite that does not run is not.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import pytest_parallel
    except ImportError:
        return []
    return pytest_parallel.args()


def with_basetemp(cmd: list[str], basetemp: str) -> list[str]:
    """`cmd` given a pytest temp root of its own, right after `-m pytest`.

    Left to itself pytest roots every run on the machine under one `pytest-of-<user>`,
    and on the way out stats every link there -- `pytest-current` included, which a run
    in another session is replacing or holding. On Windows that stat is an access-denied
    error raised after the last test, so a green suite exits 1 with no failed test to
    name (97d20f01, reproduced 2026-09-26). A directory only this run knows about cannot
    be contended; the caller creates and removes it.
    """
    return [*cmd[:3], f"--basetemp={basetemp}", *cmd[3:]]


def main(argv: list[str] | None = None) -> int:
    # The usage line names the test files by hand: they reach pytest as unknown
    # arguments, which argparse's own usage line leaves out, and a fixer told to pass
    # test files read that line as "accepts no test paths" (b8b42ded).
    parser = argparse.ArgumentParser(description=__doc__, usage=USAGE)
    parser.add_argument("--all", action="store_true", help=ALL_HELP)
    parser.add_argument("--changed", action="store_true", help="run pytest's last-failed subset")
    parser.add_argument(
        "--only", action="store_true", help="run just the named tests, not the contract tests"
    )
    args, extra = parser.parse_known_args(argv)
    targets = [a for a in extra if a]

    last_failed = ["--last-failed", "--last-failed-no-failures", "all"] if args.changed else []
    if args.changed:
        print(LAST_FAILED_NOTE)
    whole = args.all or args.changed or targets or any(os.environ.get(k) for k in FULL_SUITE_ENV)
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    groups = [targets] if args.only else explicit_runs(targets, REPO_ROOT)
    if not whole:
        planned = _plan_changed(REPO_ROOT)
        if planned == []:
            ARTIFACT.write_text("", encoding="utf-8")
            print("run-tests: nothing to run (artifact cleared)")
            return 0
        if planned is not None:
            groups = by_test_root(planned)

    for note in tier_notes(targets, REPO_ROOT):
        print(note)

    def one(group: list[str]) -> str:
        # The workers are sized per run: the memory free now is not what was free then.
        cmd = [sys.executable, "-m", "pytest", DURATIONS_FLAG, "--tb=short", "-q"]
        named = group if targets else []
        return run_pytest([*cmd, *_parallel_args(), *last_failed, *group], named)

    return _finish(_run_groups(groups, one, split=args.all and not args.changed))


def _run_groups(groups: list[list[str]], one: Callable[[list[str]], str], split: bool) -> list[str]:
    """`one` over each group, resumably; `split` cuts a run of the whole suite into parts.

    `suite_parts` is imported here and optional, as `_parallel_args` says. Nobody gives
    the command again in a tree of `ONE_RUN_ENV`, so there the suite stays one pytest.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import suite_parts
    except ImportError:
        return [one(group) for group in groups]
    once = any(os.environ.get(k) for k in ONE_RUN_ENV)
    if split and not once and groups == [[]]:
        groups = suite_parts.parts(REPO_ROOT)
    if once or len(groups) < 2:
        return [one(group) for group in groups]
    return suite_parts.run(groups, one, ARTIFACT.parent / PROGRESS, _tree_key())


def _tree_key() -> str | None:
    """`suite_parts.tree_key` for this tree; a seam the tests that stub git-less runs use."""
    import suite_parts

    return suite_parts.tree_key(REPO_ROOT)


def _plan_changed(root: Path) -> list[str] | None:
    """The test files for what changed, contracts included; None runs the suite."""
    changed = changed_paths(root)
    if changed is None:
        print("run-tests: git cannot say what changed; running the suite")
        return None
    targets, unnamed = tests_for(changed, root)
    print(
        f"run-tests: {len(targets)} test file(s) for {len(changed)} changed path(s), "
        "and the contract tests; --all runs the suite"
    )
    if changed:
        targets = with_contracts(targets, root)
    for path in unnamed:
        print(f"run-tests:   no test named for {path}")
    return targets


def serial(cmd: list[str]) -> list[str] | None:
    """`cmd` without its xdist `-n <workers>`, or None when it carries none."""
    if "-n" not in cmd[:-1]:
        return None
    at = cmd.index("-n")
    return [*cmd[:at], *cmd[at + 2 :]]


def _summarised(raw: str) -> bool:
    """Whether pytest got as far as reporting its failures."""
    return SUMMARY_BANNER in raw or "= FAILURES =" in raw


# Prefixed to the serial rerun's text, so the reader knows why the run was made twice.
SERIAL_NOTE = (
    "# the parallel run ended with no failure summary (a worker or the run itself died);"
    " this is the same tests run serially\n"
)


def tier_notes(named: list[str], root: Path = REPO_ROOT) -> list[str]:
    """A line for each named file holding tests `addopts` deselects, saying what runs them.

    None where the caller chose the marks itself with `-m`."""
    notes = []
    for path in dict.fromkeys(target_file(t) for t in named if "-m" not in named):
        if not path.endswith(".py") or not (root / path).is_file():
            continue
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        for tier in sorted(set(TIER_MARK.findall(text))):
            notes.append(
                f"run-tests: {path} holds tests marked {tier}, which this run leaves out: "
                f"{TIERS[tier]} {path} runs them"
            )
    return notes


def nothing_ran(named: list[str]) -> str:
    """The artifact's text when pytest ran no test of a run that named test files, else "".

    Such a run read "passed": a tvshell fixer's reproduction, load test and mutation check
    of a file whose every test is `ci_e2e` had each run nothing (b426d1f1). A named file
    that holds no tests by its name, a `conftest.py` or `support.py`, stays a pass. Pure.
    """
    tests = [t for t in named if Path(target_file(t)).name.startswith("test_")]
    if not tests:
        return ""
    return "\n".join(
        [
            "# source: scripts/run-tests.py",
            f"NO TEST RAN in {' '.join(tests)}: nothing was tested, so this is no pass.",
            "# every test there was deselected, by the marks `addopts` leaves out or by an option",
            *(
                f"# marked {tier}, they run with: {run} {' '.join(tests)}"
                for tier, run in TIERS.items()
            ),
        ]
    )


def run_pytest(cmd: list[str], named: list[str] | None = None) -> str:
    """Run pytest; the artifact's text for a failure, empty for a pass. `named` is what the
    caller asked for by name, which must have run something (`nothing_ran`).

    A parallel run that dies before pytest summarises -- `[gw0] node down: Not properly
    terminated` and then nothing -- names no test, and the artifact was that one line
    (79bdb858). The same tests run serially then, so the artifact names what failed.
    """
    raw, code = _pytest(cmd)
    if code == PYTEST_NO_TESTS_COLLECTED:
        return nothing_ran(named or [])
    if code == 0:
        return ""
    alone = None if _summarised(raw) else serial(cmd)
    if alone is not None:
        print("run-tests: the parallel run ended with no summary; running it serially")
        raw, code = _pytest(alone)
        if code in (0, PYTEST_NO_TESTS_COLLECTED):
            return SERIAL_NOTE + "# and serially it passed: the parallel run alone failed\n"
        return SERIAL_NOTE + _artifact(raw, code, alone)
    return _artifact(raw, code, cmd)


def _artifact(raw: str, code: int, cmd: list[str]) -> str:
    """The artifact's text for a failed run's output."""
    body = cap_failure_blocks(filter_output(raw))
    # Never leave the agent with nothing: if filtering stripped everything (an
    # unexpected pytest output shape, a collection error, a run that died), say how it
    # ended and what ran, then its last lines.
    if not body.strip():
        body = unsummarised(raw, code, cmd)
    return "# source: scripts/run-tests.py\n# fix: pytest <the failing test id> --tb=long\n" + body


# pytest's own exit codes, for a run that ended without reporting a failure.
PYTEST_EXIT_CODES = {1: "tests failed", 2: "interrupted", 3: "internal error", 4: "usage error"}
UNSUMMARISED_TAIL = 40


def unsummarised(raw: str, code: int, cmd: list[str]) -> str:
    """A failed run that named no failure: its exit code, its command, its last lines.

    A run that dies before pytest summarises -- a crash, a kill, an error at exit --
    printed only progress dots, and with two runs behind one "FAILED" line the artifact
    said neither which run failed nor how (tvshell, 4e452240). Pure.
    """
    meaning = PYTEST_EXIT_CODES.get(code) or (
        f"not pytest's: the process crashed or was killed, 0x{code & 0xFFFFFFFF:08X}"
    )
    tail = plain(raw).strip().splitlines()[-UNSUMMARISED_TAIL:] or ["(no output)"]
    return "\n".join(
        [
            f"# pytest exited {code} ({meaning}) before reporting any failure",
            f"# run: pytest {' '.join(cmd[3:])}",
            "# its last output lines follow; run that command alone to see them all",
            *tail,
        ]
    )


def _pytest(cmd: list[str]) -> tuple[str, int]:
    """Run `cmd` in a temp root of its own: its whole output and its exit code."""
    print(f"run-tests: {' '.join(cmd[2:])}")
    with tempfile.TemporaryDirectory(prefix="pytest-", ignore_cleanup_errors=True) as basetemp:
        run = with_basetemp(cmd, basetemp)
        # UTF-8 whatever the locale, and a stream a reader thread lost is empty: in
        # cp1252 one `0x9d` byte left `stdout` None and crashed the push gate (0f982488).
        result = subprocess.run(
            run, cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    raw = (result.stdout or "") + (result.stderr or "")
    for line in durations_report(raw):
        print(line)
    return raw, result.returncode


def _finish(failures: list[str]) -> int:
    """Write the artifact for what failed -- an empty text is a pass -- and the exit code."""
    failures = [text for text in failures if text]
    if not failures:
        # Clear on pass, so a stale artifact never sends the next agent chasing a
        # failure that is already fixed.
        ARTIFACT.write_text("", encoding="utf-8")
        print(f"run-tests: passed (artifact cleared: {ARTIFACT.relative_to(REPO_ROOT)})")
        return 0
    ARTIFACT.write_text("\n\n".join(failures) + "\n", encoding="utf-8")
    echo_in_ci(ARTIFACT)
    print(f"run-tests: FAILED — details in {ARTIFACT.relative_to(REPO_ROOT)}")
    return 1


def echo_in_ci(artifact: Path) -> None:
    """Print the artifact into a GitHub Actions log, folded; elsewhere, nothing.

    A CI run's own log is the evidence a fixer reads (`gh run view --log-failed`), and
    the artifact is an upload it has to know to fetch: a reland fixer found only
    "details in logs/test-failures.log" there and had to reproduce Linux-only failures
    on Windows (1f45577b). On a workstation the file is on disk and the terminal stays a
    status line.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    print(f"::group::{artifact.name}")
    print(artifact.read_text(encoding="utf-8", errors="replace").rstrip("\n"))
    print("::endgroup::")


if __name__ == "__main__":
    # Re-exec under the project's own virtualenv, built first when it is missing, unless
    # this interpreter is the one to use. Invoked as `python scripts/run-tests.py` from an
    # agent's shell, `python` is whatever is on PATH -- which on a workstation is the bare
    # install, not the `.venv` holding the dev tools -- and the whole run died on "No
    # module named pytest" with an artifact carrying only that line. `project_python`
    # explains why an interpreter is resolved rather than a PATH: an agent's shell is
    # never an activated one.
    #
    # In the `__main__` guard rather than inside `main()` so that a test calling `main()`
    # directly stays in-process and testable.
    code = _reexec("pytest")
    sys.exit(main() if code is None else code)
