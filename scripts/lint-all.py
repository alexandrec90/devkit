#!/usr/bin/env python3
"""Run every linter and write the failures to a single parseable artifact.

devkit's own copy of the lint runner it ships in `templates/core/scripts/`. The
contract is the same one CLAUDE.md describes: an agent fixing lint reads
`logs/lint-errors.log`, never the terminal. So this script keeps the terminal to a
status line plus the artifact path, and puts everything actionable in the file — on
failure *and* on success, where it writes an empty artifact so a stale run cannot
mislead the next agent.

Auto-fix runs before the reporting pass, so only genuinely unfixable errors are
reported and the agent never burns a cycle on something `ruff --fix` already solved.

**Two deliberate differences from the template version**, both because devkit is
upstream rather than a consumer:

  - It formats `scripts/hooks/` instead of protecting it. A generated project must
    not rewrite its vendored harness (`sync-devkit.py --check` fails the build over
    a byte of drift it cannot fix in source), so the template carries a
    `NO_FIX_SCOPE`. Here those files are the source of truth, CI gates them with
    `ruff format --check .`, and formatting them is the whole point.
  - `templates/` is excluded rather than linted. Its `.py` files are *content*: they
    are linted by the `ruff.toml` that ships alongside them into each generated
    project, which carries the `scripts/**` allowances they need. Linting them under
    devkit's own config reports findings that are correct there and wrong here.

Usage:
    python scripts/lint-all.py            # whole repo
    python scripts/lint-all.py --changed  # working-tree diff vs HEAD, plus untracked
    python scripts/lint-all.py --paths a.py b.md  # exactly these (/ship's branch diff)

A narrowed run (`--changed`, `--paths`) also runs the commit stage's `detect-secrets`
hook over every file it names, Python or not, unless `--no-secrets` is given.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Linters that come from `pyproject.toml`'s dev group, so a missing one is a broken
# environment rather than an absent optional tool.
#
# **This distinction is the whole of the fix.** `run_tool` degrades a missing tool to a
# terminal note and returns "" — the same value it returns when a tool PASSED — so a run
# where every linter was skipped produced no sections and printed `lint-all: clean`. That
# is a false negative on every rule at once, and it is indistinguishable at a glance from
# the real thing. The node tools are genuinely optional (nothing here declares them), so
# they keep the old behaviour; these do not. `detect-secrets` runs through pre-commit,
# which the same dev group declares, and is only attempted where the config declares it.
REQUIRED_TOOLS = ("ruff", "mypy", "detect-secrets")

# Names passed to `run_tool` that were skipped for want of the tool. Module-level because
# `run_tool` is called from eight places and threading an accumulator through all of them
# would obscure the one line that matters; `main` clears it on entry.
_SKIPPED: list[str] = []
ARTIFACT = REPO_ROOT / "logs" / "lint-errors.log"

# What mypy type-checks. Unlike a generated project's copy, this includes
# `scripts/hooks/` — devkit owns that code, so a type error there is devkit's to fix.
MYPY_SCOPE = ["scripts", "tests"]

# The platform mypy checks for: the PR gate's, which runs on Linux. mypy narrows on
# `sys.platform`, so a Windows run type-checked the Windows branch and passed code the
# gate's Linux runner then failed (`Name "winreg" is not defined`, tvshell, 2026-12-08).
# `templates/core/scripts/lint-all.py.tmpl` defaults to the same one, and lets a project
# declare another in `[tool.mypy] platform`.
MYPY_PLATFORM = "linux"

# Repo-relative prefixes that are content, not devkit source. `ruff.toml` and
# `pyproject.toml` already exclude these, but a config `exclude` does **not** apply to
# a path passed explicitly on the command line unless `force-exclude` is set — and
# `--changed` passes explicit paths. ruff.toml sets `force-exclude` for that reason;
# this filter is the same guard for mypy, which has no equivalent setting, and it keeps
# `--changed` from spending a pass on files neither tool will report on anyway.
EXCLUDED_PREFIXES = ("templates/",)

# dotenv-linter v4 takes a subcommand; a bare file list is rejected as an
# unrecognised one, which reaches the artifact as a usage error no source edit can
# fix. `--plain` keeps ANSI colour codes out of a file something else has to parse,
# and `--skip-updates` stops the linter making a network call on every run.
#
# UnorderedKey is ignored deliberately, and narrowly — it is the one check here with
# no correctness content. It wants every key alphabetised within its blank-line
# group, which in a generated `.env.example` means DATABASE_URL resequenced after the
# POSTGRES_* components it is built from, ARCHIVE_ROOT after the S3 overrides that
# only apply when it is *not* used, and the host ports shuffled out of service order.
# That grouping is the file's entire documentation value. Per the lint policy in
# `.claude/rules/engineering.md`: a rule that fires on what a formatter would decide
# is misconfigured, so turn it off rather than train everyone to read past it.
DOTENV_CMD = [
    "dotenv-linter",
    "check",
    "--plain",
    "--skip-updates",
    "--ignore-checks",
    "UnorderedKey",
]


def changed_paths() -> list[str]:
    """Every tracked-but-modified plus untracked path, relative to the repo root.

    `ls-files` asks first: refused a repository, it names the refusal, where `diff`
    falls back to `--no-index` and prints its usage instead.
    """
    untracked = _git("ls-files", "--others", "--exclude-standard")
    tracked = _git("diff", "--name-only", "HEAD")
    return sorted({n for n in (tracked + untracked) if (REPO_ROOT / n).exists()})


def explicit_paths(paths: list[str]) -> list[str]:
    """Exactly the paths given, normalised, minus any that no longer exist.

    `--paths` is how a caller that knows its own scope states it. `/ship` is the
    motivating one: it insists on a clean tree and then had only `--changed` to ask
    with, whose set is the working tree *versus HEAD* — empty, by construction, for
    every commit it was about to push. The gate passed having linted nothing.

    A deleted path is dropped rather than passed on: there is nothing left to lint,
    and ruff/mypy treat a missing argument as a usage error that fails the whole run.

    Normalisation comes *before* the existence test, not after. A backslash is a literal
    filename character off Windows, so testing the raw path there drops every separator
    a Windows caller sent -- silently, into the one answer that means "lint nothing".
    """
    normalised = {n.replace("\\", "/") for n in paths}
    return sorted(n for n in normalised if (REPO_ROOT / n).exists())


def python_targets(paths: list[str]) -> list[str]:
    """The lintable .py files among `paths`."""
    return [n for n in paths if n.endswith(".py") and not n.startswith(EXCLUDED_PREFIXES)]


def changed_python_files() -> list[str]:
    """Tracked-but-modified plus untracked .py files, relative to the repo root."""
    return python_targets(changed_paths())


def env_files(limit_to: list[str] | None = None) -> list[str]:
    """Root-level `.env*` files, optionally narrowed to a changed-file list.

    `.env` itself is gitignored and machine-local, so in practice this is
    `.env.example` — the file every new clone copies, and therefore the one whose
    typos are worth catching. devkit has none of either; the pass is inert here and
    live in any generated project with a Docker tier, which is the point of reading
    the filesystem instead of hardcoding a list.
    """
    found = sorted(p.name for p in REPO_ROOT.glob(".env*") if p.is_file())
    return found if limit_to is None else [p for p in found if p in set(limit_to)]


# The commit-stage hook a narrowed run also runs, through pre-commit so its `exclude` and
# the `# pragma: allowlist secret` convention are the commit's own. Without it every check
# a fixer runs before `/ship` passed a hard-coded key that the commit then refused, which
# cost a whole second fixer dispatch to learn (08654413). Not named `SECRETS_*`: the
# scanner reads any assignment to a name holding that word as a keyword secret.
SCAN_HOOK_ID = "detect-secrets"
PRECOMMIT_CONFIG = ".pre-commit-config.yaml"


def secrets_targets(selected: list[str], skip: bool) -> list[str]:
    """The files the secrets pass scans: every selected one, of any type, or none.

    None when `skip` (`--no-secrets`, which the Stop hook sends on every turn) or when
    this repo's pre-commit config does not declare the hook -- a repo without it has no
    secrets pass to mirror, and pre-commit would fail the run naming a missing hook id.
    Narrowed runs only: a whole-repo run is CI's, where pre-commit runs every hook.
    """
    config = REPO_ROOT / PRECOMMIT_CONFIG
    if skip or not selected or not config.is_file():
        return []
    declared = re.search(rf"id:\s*{SCAN_HOOK_ID}\s*$", config.read_text(encoding="utf-8"), re.M)
    return selected if declared else []


def secrets_section(paths: list[str]) -> str:
    """The detect-secrets section for `paths`, run as the commit hook would run it."""
    if not paths:
        return ""
    cmd = [sys.executable, "-m", "pre_commit", "run", SCAN_HOOK_ID, "--files", *paths]
    hint = "remove the secret, or mark a false positive `# pragma: allowlist secret`"
    return run_tool(SCAN_HOOK_ID, cmd, hint)


class GitFailed(RuntimeError):
    """git could not say what changed, so the `--changed` set is unknown, not empty."""


def _git(*args: str) -> list[str]:
    """git's output lines; `GitFailed` when git could not answer.

    It used to return `[]` on any non-zero exit, so a refusal -- `detected dubious
    ownership` in a tree an elevated process made -- read as a clean tree with nothing
    changed, and `--changed` printed "nothing to do" over a modified file (9feac8aa).
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True
        )
    except OSError as exc:
        raise GitFailed(f"`git {' '.join(args)}` could not start: {exc}") from exc
    if result.returncode != 0:
        why = (
            " ".join((result.stderr or result.stdout).split())[:300] or f"exit {result.returncode}"
        )
        raise GitFailed(f"`git {' '.join(args)}` failed: {why}")
    return result.stdout.splitlines()


def scope_unknown(exc: GitFailed) -> int:
    """Report a `--changed` run that could not learn its scope: a failure, never a skip."""
    print(f"lint-all: FAILED — {exc}")
    print(f"  nothing was linted; name the files with --paths. Details in {ARTIFACT.name}")
    _write_artifact(f"# git\n# fix: make git work in this tree, or pass --paths\n{exc}\n\n")
    return 1


def _missing_module(cmd: list[str]) -> bool:
    """True when `cmd` is a `-m` invocation of a module this interpreter lacks.

    The linters run as `[sys.executable, "-m", tool, ...]`, so the executable always
    exists and `subprocess.run` never raises FileNotFoundError — the interpreter
    itself exits 1 with "No module named mypy" on stderr. Without this probe that
    text lands in the artifact as an unfixable finding, which is the exact outcome
    run_tool's contract exists to prevent. Probing beats matching the message: the
    subprocess runs under sys.executable, so find_spec here answers for the very
    interpreter that would run it.
    """
    if len(cmd) < 3 or cmd[0] != sys.executable or cmd[1] != "-m":
        return False
    try:
        return importlib.util.find_spec(cmd[2]) is None
    except (ImportError, ValueError):
        return True


# An agent's shell sets `FORCE_COLOR` (Claude Code: 3), which ruff and mypy obey even
# into a pipe, so a finding would reach the artifact wrapped in escape codes.
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# Wall-clock bound on one linter, in seconds. See the template's copy for why.
TOOL_TIMEOUT = 600.0
# The head of the block `ruff check --fix --show-fixes` lists its fixes under.
FIXED_HEAD = re.compile(r"^Fixed \d+ errors?:$")


def run_tool(name: str, cmd: list[str], fix_hint: str, timeout: float = TOOL_TIMEOUT) -> str:
    """Run one linter; return its artifact section, or "" when it passed or was absent.

    A missing tool is NOT a failure. Writing "command not found" into the artifact
    would hand the agent something it cannot fix in the source tree, so it degrades
    to a terminal note instead. A tool still running after `timeout` seconds IS one: a
    linter that never answered has not passed, so it gets a section naming the bound.
    `cmd` is an argv, never a shell line -- with a shell in between, the kill would
    reach only the shell and the linter would hold the pipe open past the bound.
    """
    if _missing_module(cmd):
        _SKIPPED.append(name)
        print(f"  {name}: not installed — skipped")
        return ""
    try:
        # ruff and mypy write UTF-8 whatever the console's code page, and `text=True` read
        # it as cp1252 on Windows: ruff's multiplication sign came out as two letters.
        result = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        _SKIPPED.append(name)
        print(f"  {name}: not installed — skipped")
        return ""
    except subprocess.TimeoutExpired:
        print(f"  {name}: TIMED OUT after {timeout:g}s")
        hung = f"{name} was killed after {timeout:g}s with no result: the tool hung"
        return f"# {name}\n# fix: run `{' '.join(cmd)}` by hand to see where\n{hung}\n\n"
    if result.returncode == 0:
        print(f"  {name}: ok")
        return ""
    body = ANSI.sub("", result.stdout + result.stderr).strip()
    print(f"  {name}: FAILED")
    return f"# {name}\n# fix: {fix_hint}\n{body}\n\n"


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


def not_clean_reason() -> str:
    """The line to print when a REQUIRED linter could not run, else "".

    Asked before the `clean` line, because a required linter that could not run is not a
    finding to write into the artifact — it is a statement that the run cannot be
    believed, and the honest exit code for that is non-zero. Printing `clean` there is
    exactly the failure this guard exists to stop.
    """
    absent = [name for name in _SKIPPED if name in REQUIRED_TOOLS]
    if not absent:
        return ""
    return (
        f"\nlint-all: NOT CLEAN — {', '.join(absent)} could not be run, so nothing was "
        f"checked for the rules they own. They are declared in pyproject.toml: install "
        f"them (`uv sync --all-extras --all-groups`) or run under the project's .venv."
    )


def applied_fixes(output: str) -> list[str]:
    """`path -- <count> <times> <rule> (<name>), ...` per file the `--show-fixes` block of
    a `ruff check --fix` run names; none when it fixed nothing.

    An unsafe fix changes code, not layout: F841 deleted an assignment from a test being
    written, and the run said only "ruff: ok" (802b5602). Each change is printed so a
    rewrite is never silent, as the commit stage's own fixers are not. Read with the
    colour stripped: under `FORCE_COLOR` the head arrives wrapped in escape codes.
    """
    rows = ANSI.sub("", output).splitlines()
    start = next((i for i, row in enumerate(rows) if FIXED_HEAD.match(row)), len(rows))
    files: list[tuple[str, list[str]]] = []
    for row in rows[start + 1 :]:
        if not row.strip():
            break
        if row.startswith("- "):
            files.append((row[2:].rstrip(":"), []))
        elif files:
            files[-1][1].append(row.strip())
    return [f"{path} -- {', '.join(codes)}" for path, codes in files]


def reformatted_files(diff: str) -> list[str]:
    """The files a `ruff format --diff` run would rewrite, read off its `+++` headers.

    A format rewrites as silently as an unsafe fix: on an uncommitted merge `--changed`
    took main's unformatted tests into scope, and the run said only "lint-all: clean"
    while it rewrote them (1bff3f1e). The `+++` header is the one per-file line every
    ruff version prints; colour is stripped first, as for `applied_fixes`.
    """
    rows = ANSI.sub("", diff).splitlines()
    return [row[4:].strip().replace("\\", "/") for row in rows if row.startswith("+++ ")]


def _format(scope: list[str]) -> None:
    """`ruff format` over `scope`, naming each file it rewrote."""
    ruff = [sys.executable, "-m", "ruff", "format", *scope]
    diff = subprocess.run(
        [*ruff, "--diff"], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace"
    )
    for path in reformatted_files(diff.stdout or ""):
        print(f"  ruff format rewrote {path}")
    subprocess.run(ruff, cwd=REPO_ROOT, capture_output=True)


def python_sections(targets: list[str]) -> str:
    """The ruff and mypy sections for `targets`, the whole repo when empty."""
    scope = targets or ["."]
    # Auto-fix first, then report. Both ruff passes mutate the same files, so they
    # must stay sequential relative to each other. No `--exclude` guard here: see the
    # module docstring — devkit formats its own harness, and CI's `ruff format --check`
    # is what would fail if it did not.
    fixed = subprocess.run(
        [sys.executable, "-m", "ruff", "check", *scope, "--fix", "--unsafe-fixes", "--show-fixes"],
        cwd=REPO_ROOT,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    for line in applied_fixes(fixed.stdout or ""):
        print(f"  ruff --fix changed {line}")
    _format(scope)
    return run_tool(
        "ruff",
        [sys.executable, "-m", "ruff", "check", *scope, "--output-format=full"],
        "ruff check . --fix --unsafe-fixes",
    ) + run_tool(
        "mypy",
        [
            sys.executable,
            "-m",
            "mypy",
            *(targets or MYPY_SCOPE),
            "--show-error-codes",
            "--platform",
            MYPY_PLATFORM,
        ],
        f"mypy {' '.join(MYPY_SCOPE)} --show-error-codes --platform {MYPY_PLATFORM}",
    )


def main(argv: list[str] | None = None) -> int:
    _SKIPPED.clear()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--changed", action="store_true", help="lint only the working-tree diff")
    parser.add_argument(
        "--paths",
        nargs="+",
        metavar="FILE",
        default=[],
        help="lint exactly these files, scoped as --changed is (used by /ship for the branch diff)",
    )
    # The Stop hook passes `--no-secrets` unconditionally — see the same argument in
    # `templates/core/scripts/lint-all.py.tmpl` for why, and why *parsing* it is part
    # of the contract rather than optional politeness. Here it skips `secrets_section`.
    parser.add_argument(
        "--no-secrets",
        action="store_true",
        help="skip the detect-secrets pass a --changed or --paths run makes",
    )
    args = parser.parse_args(argv)

    # `--paths` and `--changed` are the same narrowing, differing only in who names the
    # files; everything downstream treats them identically.
    scoped = args.changed or bool(args.paths)
    selected: list[str] = []
    if scoped:
        try:
            selected = explicit_paths(args.paths) if args.paths else changed_paths()
        except GitFailed as exc:
            return scope_unknown(exc)
    changed = selected if scoped else None
    targets = python_targets(selected)
    envs = env_files(changed)
    secrets = secrets_targets(selected, args.no_secrets)
    if scoped and not (targets or envs or secrets):
        print("lint-all: no changed files this run lints; nothing to do.")
        _write_artifact("")
        return 0

    label = f"{len(selected)} file(s)" if scoped else "whole repo"
    print(f"lint-all: {label}")

    sections = ""
    # A narrowed run with only an `.env` edit leaves `targets` empty, and the scope then
    # falls back to `["."]` — which would silently widen a per-turn check into a
    # whole-repo pass. Gate the Python passes on having Python to lint.
    if targets or not scoped:
        sections += python_sections(targets)

    # A real executable rather than a `-m` module, so run_tool's FileNotFoundError
    # branch is what degrades a missing one to a terminal note. The workflow files are
    # not linted here: actionlint runs from `.pre-commit-config.yaml`, where pre-commit
    # builds the binary itself, instead of being a note on every machine without it.
    if envs:
        sections += run_tool("dotenv-linter", [*DOTENV_CMD, *envs], " ".join([*DOTENV_CMD, *envs]))
    sections += secrets_section(secrets)
    return report(sections)


def report(sections: str) -> int:
    """Write the artifact, print the status line, and return the run's exit code."""
    _write_artifact(sections)

    if unusable := not_clean_reason():
        print(unusable)
        return 1

    if sections:
        echo_in_ci(ARTIFACT)
        print(f"\nlint-all: FAILED — details in {ARTIFACT.relative_to(REPO_ROOT)}")
        return 1
    print(f"\nlint-all: {clean_word()} (artifact cleared: {ARTIFACT.relative_to(REPO_ROOT)})")
    if unchecked := unchecked_note():
        print(unchecked)
    return 0


def echo_in_ci(artifact: Path) -> None:
    """Print the artifact into a GitHub Actions log, folded; elsewhere, nothing.

    `run-tests.py`'s twin: a CI log saying only "details in logs/lint-errors.log" left
    a fixer reading `gh run view --log-failed` with no finding to work (1f45577b).
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    print(f"::group::{artifact.name}")
    print(artifact.read_text(encoding="utf-8", errors="replace").rstrip("\n"))
    print("::endgroup::")


def clean_word() -> str:
    """`clean`, or `clean for what ran` when an optional linter was skipped over files."""
    return "clean for what ran" if unchecked_note() else "clean"


def unchecked_note() -> str:
    """The line naming the optional linters skipped over files they had to check, else "".

    An optional tool's absence is no reason to fail the run, but it is no `clean` either:
    d2-trader's fixer read `lint-all: clean` over a `.env.example` the PR gate's
    dotenv-linter refused, with `dotenv-linter: not installed — skipped` scrolled above it
    (b1b1014b). `run_tool` is called only with files, so a name here had something to say.
    """
    skipped = [name for name in _SKIPPED if name not in REQUIRED_TOOLS]
    if not skipped:
        return ""
    return (
        f"lint-all: NOT CHECKED here — {', '.join(skipped)} is not installed on this "
        f"machine, so only the PR gate judges the files it owns."
    )


def _write_artifact(sections: str) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    header = "# source: scripts/lint-all.py\n" if sections else ""
    ARTIFACT.write_text(header + sections, encoding="utf-8")


if __name__ == "__main__":
    # Same reasoning as `run-tests.py`: an agent's shell is never an activated one, so
    # resolve the interpreter that holds the tools rather than hoping for a PATH. Without
    # it, this script's most common invocation skipped every linter and printed `clean`.
    _code = _reexec("ruff")
    if _code is not None:
        sys.exit(_code)
    sys.exit(main())
