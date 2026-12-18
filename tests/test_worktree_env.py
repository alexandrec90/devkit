"""`scripts/worktree_env.py`: the global post-checkout hook that keeps a worktree's
compose project off its checkout's.

The decisions are pure and driven as such. `main` is driven against real repos on disk,
because what it asks git -- `--git-common-dir` against `--git-dir`, and `check-ignore` --
is the thing under test, and a stub would only assert that the stub works.
"""

from __future__ import annotations

import importlib
import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from support import REPO_ROOT, load_script, worktree_tiers

wt_env = load_script("scripts/worktree_env.py")

NULL40 = "0" * 40
NULL64 = "0" * 64
# A git object id, standing in for a commit that exists: `post-checkout` is handed one and
# only its all-zeros form means anything here. Not a credential -- detect-secrets reads
# any 40 hex characters as one.
REAL = "26cca5d8c62f3fca3e26bac581711fd66e196d05"  # pragma: allowlist secret


def _git(root: Path, *args: str):
    """git in `root`, with this machine's global config out of the way.

    `core.hooksPath` is a global branch policy here (`install-git-policy.py`), so a
    fixture repo left to inherit it would be judged by it -- and, once this hook is
    installed, would run the very thing under test."""
    return subprocess.run(
        ["git", "-C", str(root), "-c", f"core.hooksPath={root / '.nohooks'}", *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _repo(path: Path, compose: bool = True, ignore_env: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    (path / ".gitignore").write_text(".env\n" if ignore_env else "logs/\n", encoding="utf-8")
    if compose:
        (path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "seed")
    return path


def _worktree(checkout: Path, at: Path, branch: str = "topic") -> Path:
    _git(checkout, "worktree", "add", "--quiet", str(at), "-b", branch)
    return at


# --- when this hook is even talking about a new tree ------------------------


@pytest.mark.parametrize(
    "old_oid, flag, fresh",
    [
        (NULL40, "1", True),  # `git worktree add`
        (NULL64, "1", True),  # ...in a sha256 repository
        (REAL, "1", False),  # an ordinary `git checkout <branch>`
        (NULL40, "0", False),  # `git checkout -- path`: a FILE checkout, no tree moved
        ("", "1", False),
        (NULL40, "", False),
    ],
)
def test_only_a_freshly_created_tree_is_this_hooks_business(old_oid, flag, fresh):
    """Both conditions carry weight. The flag separates a branch checkout from a file
    checkout, which moves no tree; the all-zero old OID separates a tree that has just
    come into existence from every `git checkout` in one that already had a `.env`."""
    assert wt_env.is_fresh_checkout(old_oid, flag) is fresh


# --- the name -----------------------------------------------------------------


def test_the_project_name_carries_the_repo_as_well_as_the_worktree():
    """Compose project names are global to the docker daemon rather than scoped per
    repository, so two repos each with a worktree called `main` would be one project."""
    assert wt_env.compose_project("carameli", "carameli") == "carameli-carameli"
    assert wt_env.compose_project("carameli", "tidy-munching-alpaca") == (
        "carameli-tidy-munching-alpaca"
    )


def test_the_name_is_never_the_checkouts_own():
    """The whole point: `<repo>-<worktree>` cannot equal `<repo>`, whatever the runtime
    called the directory -- which is what stops a Codex worktree named after its repo
    adopting the checkout's containers and volumes."""
    assert wt_env.compose_project("carameli", "carameli") != wt_env.compose_project(
        "carameli", ""
    ).rstrip("-")


def test_the_name_is_normalised_the_way_compose_normalises_one():
    assert wt_env.compose_project("Carameli", "Fix/320") == "carameli-fix320"
    assert wt_env.compose_project("_repo", "x").startswith("repo")


# --- what gets written --------------------------------------------------------


def test_an_absent_env_is_created_with_the_note_and_the_assignment():
    out = wt_env.rendered("", "carameli-topic")
    assert "COMPOSE_PROJECT_NAME=carameli-topic" in out
    assert "Delete the line" in out


def test_an_existing_env_is_appended_to_rather_than_rewritten():
    """The file is the project's, not devkit's. The box tier owns a whole managed block
    in a `.env` it seeded itself; this hook copies a missing one and adds one line."""
    out = wt_env.rendered("DATABASE_URL=postgres://x\n", "carameli-topic")
    assert out.startswith("DATABASE_URL=postgres://x\n")
    assert "COMPOSE_PROJECT_NAME=carameli-topic" in out


def test_a_file_with_no_trailing_newline_does_not_lose_its_last_line():
    out = wt_env.rendered("A=1", "n")
    assert "A=1\n" in out
    assert "COMPOSE_PROJECT_NAME=n" in out


@pytest.mark.parametrize(
    "existing",
    [
        "COMPOSE_PROJECT_NAME=mine\n",
        "  COMPOSE_PROJECT_NAME = mine\n",
        "export COMPOSE_PROJECT_NAME=mine\n",
    ],
)
def test_a_name_the_project_already_set_is_left_exactly_alone(existing):
    """A second assignment would silently win, so recognising the spellings git might
    have left there is the difference between idempotent and destructive."""
    assert wt_env.already_named(existing) is True
    assert wt_env.rendered(existing, "other") == existing


def test_a_similar_looking_key_is_not_that_key():
    assert wt_env.already_named("MY_COMPOSE_PROJECT_NAME=x\n") is False


def test_has_compose_file_accepts_every_name_compose_itself_looks_for(tmp_path):
    """A project that spells it `compose.yaml` has a stack just as much as one that
    spells it `docker-compose.yml`, and missing it would leave that project exposed."""
    for name in wt_env.COMPOSE_FILES:
        tree = tmp_path / name.replace(".", "_")
        tree.mkdir()
        assert wt_env.has_compose_file(tree) is False
        (tree / name).write_text("services: {}\n", encoding="utf-8")
        assert wt_env.has_compose_file(tree) is True


def test_ignores_env_reads_the_projects_own_gitignore(tmp_path):
    """`check-ignore --quiet` answers in its exit code and prints nothing, so this reads
    the code directly -- stdout cannot tell the two answers apart. Any failure answers
    False: the hook declines rather than creating a file in a repo it could not ask."""
    ignoring = _repo(tmp_path / "ignoring", ignore_env=True)
    tracking = _repo(tmp_path / "tracking", ignore_env=False)
    assert wt_env.ignores_env(ignoring) is True
    assert wt_env.ignores_env(tracking) is False
    assert wt_env.ignores_env(tmp_path / "not-a-repo") is False


# --- end to end, against real worktrees ---------------------------------------


def test_a_worktree_gets_a_project_name_of_its_own(tmp_path):
    """The hazard, closed: the worktree is deliberately named after the repo, which is
    what `codex --worktree` does and what makes compose adopt the checkout's stack."""
    checkout = _repo(tmp_path / "carameli")
    tree = _worktree(checkout, tmp_path / "elsewhere" / "carameli")

    assert wt_env.main([NULL40, REAL, "1"], root=tree) == 0
    written = (tree / ".env").read_text(encoding="utf-8")
    assert "COMPOSE_PROJECT_NAME=carameli-carameli" in written
    assert not (checkout / ".env").exists()


def test_running_twice_writes_the_same_file(tmp_path):
    checkout = _repo(tmp_path / "carameli")
    tree = _worktree(checkout, tmp_path / "wt")
    wt_env.main([NULL40, REAL, "1"], root=tree)
    once = (tree / ".env").read_text(encoding="utf-8")
    wt_env.main([NULL40, REAL, "1"], root=tree)
    assert (tree / ".env").read_text(encoding="utf-8") == once


def test_the_checkout_itself_is_never_written_to(tmp_path):
    """`--git-common-dir` equals `--git-dir` there, which is how a checkout is told from
    a worktree without any path convention -- the reason this answers for a nested Claude
    worktree, a detached Codex one and a `git worktree add` somebody typed."""
    checkout = _repo(tmp_path / "carameli")
    assert wt_env.checkout_of(checkout) is None
    assert wt_env.main([NULL40, REAL, "1"], root=checkout) == 0
    assert not (checkout / ".env").exists()


def test_a_worktree_with_no_stack_gets_nothing(tmp_path):
    """devkit's own worktrees have no compose file, and a `.env` created there would be a
    file nobody asked for in a repo with nothing to configure."""
    checkout = _repo(tmp_path / "devkit", compose=False)
    tree = _worktree(checkout, tmp_path / "wt")
    assert wt_env.main([NULL40, REAL, "1"], root=tree) == 0
    assert not (tree / ".env").exists()


def test_a_project_that_tracks_its_env_is_left_alone(tmp_path):
    """Creating an untracked file in a repo that does not ignore it would put a permanent
    entry in every `git status`, which is the cost this harness refuses elsewhere."""
    checkout = _repo(tmp_path / "carameli", ignore_env=False)
    tree = _worktree(checkout, tmp_path / "wt")
    assert wt_env.main([NULL40, REAL, "1"], root=tree) == 0
    assert not (tree / ".env").exists()


def test_an_ordinary_branch_checkout_in_an_existing_tree_writes_nothing(tmp_path):
    checkout = _repo(tmp_path / "carameli")
    tree = _worktree(checkout, tmp_path / "wt")
    assert wt_env.main([REAL, REAL, "1"], root=tree) == 0
    assert not (tree / ".env").exists()


def test_the_hook_never_fails_the_command_that_created_the_worktree(tmp_path):
    """git ignores a `post-checkout` status, so the only harm this could do is a
    traceback printed over somebody's `worktree add`. Every path returns 0, including a
    directory that is not a repository at all and a call with no arguments."""
    assert wt_env.main([], root=tmp_path) == 0
    assert wt_env.main([NULL40, REAL, "1"], root=tmp_path / "nowhere") == 0


def test_name_compose_project_reports_a_write_and_is_silent_on_a_rerun(tmp_path):
    checkout = _repo(tmp_path / "carameli")
    tree = _worktree(checkout, tmp_path / "wt")
    assert "COMPOSE_PROJECT_NAME=carameli-wt" in wt_env.name_compose_project(tree, checkout)
    assert wt_env.name_compose_project(tree, checkout) == ""


def test_a_tree_gets_its_checkouts_env_before_the_compose_name(tmp_path):
    """481859f1: a productivity-tracker tree held only the managed line, so no
    `DATABASE_URL`, and every Postgres test errored until a session improvised one."""
    checkout = _repo(tmp_path / "tracker")
    (checkout / ".env").write_text("DATABASE_URL=the-checkouts-db\n", "utf-8")
    tree = _worktree(checkout, tmp_path / "wt")
    said = wt_env.name_compose_project(tree, checkout)
    assert "seeded from the checkout's .env" in said
    written = (tree / ".env").read_text(encoding="utf-8")
    assert written.startswith("DATABASE_URL=the-checkouts-db\n")
    assert "COMPOSE_PROJECT_NAME=tracker-wt" in written


def test_a_checkout_with_no_env_seeds_the_tree_from_its_example(tmp_path):
    checkout = _repo(tmp_path / "d2-trader")
    (checkout / ".env.example").write_text("DATABASE_URL=the-example-db\n", "utf-8")
    tree = _worktree(checkout, tmp_path / "wt")
    assert "seeded from the checkout's .env.example" in wt_env.name_compose_project(tree, checkout)
    assert (tree / ".env").read_text(encoding="utf-8").startswith("DATABASE_URL=")


def test_a_trees_own_env_is_never_reseeded(tmp_path):
    checkout = _repo(tmp_path / "carameli")
    (checkout / ".env").write_text("DATABASE_URL=checkout\n", "utf-8")
    tree = _worktree(checkout, tmp_path / "wt")
    (tree / ".env").write_text("DATABASE_URL=mine\n", encoding="utf-8")
    assert "seeded" not in wt_env.name_compose_project(tree, checkout)
    assert (tree / ".env").read_text(encoding="utf-8").startswith("DATABASE_URL=mine\n")


def test_a_tree_on_a_pinned_stack_still_gets_the_checkouts_env(tmp_path):
    """The pin keeps the compose name off, never the database settings: ibkr_trader's
    trees share its one database, which they can reach only with its `.env`."""
    checkout = _repo(tmp_path / "ibkr_trader")
    (checkout / "docker-compose.yml").write_text("name: ibkr_trader\nservices: {}\n", "utf-8")
    (checkout / ".env").write_text("DATABASE_URL=shared\n", encoding="utf-8")
    _git(checkout, "commit", "-qam", "pin")
    tree = _worktree(checkout, tmp_path / "wt")
    said = wt_env.name_compose_project(tree, checkout)
    assert "seeded" in said and "shares that stack" in said
    assert (tree / ".env").read_text(encoding="utf-8") == "DATABASE_URL=shared\n"


def test_a_compose_file_that_pins_its_name_keeps_every_worktree_on_one_stack(tmp_path):
    """244b4d87: ibkr_trader pins `name: ibkr_trader` so every worktree reaches the one
    database. `COMPOSE_PROJECT_NAME` outranks that pin, so writing it started a second,
    empty Postgres on the same host port; the tree is left to the project's own name."""
    checkout = _repo(tmp_path / "ibkr_trader")
    (checkout / "docker-compose.yml").write_text(
        "# shared infra\n\nname: ibkr_trader\n\nservices:\n  db:\n    image: x\n",
        encoding="utf-8",
    )
    _git(checkout, "commit", "-qam", "pin")
    tree = _worktree(checkout, tmp_path / "wt")
    said = wt_env.name_compose_project(tree, checkout)
    assert "shares that stack" in said and "ibkr_trader" in said
    assert not (tree / ".env").exists()


@pytest.mark.parametrize(
    ("text", "pinned"),
    [
        ("name: ibkr_trader\nservices: {}\n", "ibkr_trader"),
        ('name: "quoted"  # why\n', "quoted"),
        ("name: ${STACK:-x}\n", "${STACK:-x}"),
        ("services:\n  db:\n    name: not-top-level\n", ""),  # a key inside a service
        ("services: {}\n# name: commented\n", ""),
    ],
)
def test_only_a_top_level_name_is_a_pin(tmp_path, text, pinned):
    (tmp_path / "compose.yaml").write_text(text, encoding="utf-8")
    assert wt_env.pinned_name(tmp_path) == pinned


# --- the worktree's own interpreter -------------------------------------------
# A `claude --worktree` tree starts with no `.venv`, so every test run in it borrows the
# checkout's interpreter. The agent hooks that used to close that gap are the ones
# `DEVKIT_HOOKS_OFF` switches off; this hook fires whoever cut the tree, and provisions
# under the conditions that keep it seconds rather than minutes.


def _facts(**overrides):
    base = dict(locked=True, own_venv=False, checkout_venv=True, uv="uv")
    base.update(overrides)
    return wt_env.Toolchain(**base)


def test_a_locked_worktree_of_a_provisioned_checkout_gets_a_uv_sync():
    assert _facts().command() == ("uv", "sync", "--all-extras", "--all-groups")


def test_the_manifests_python_pin_reaches_the_sync():
    """`requires-python` in a lock is a floor, so a project pinned to 3.12 resolves
    happily on 3.14 unless the version is passed through -- the same reason
    `worktree.provision_steps` appends it to its own `uv sync`."""
    assert _facts(python_version="3.12").command()[-2:] == ("--python", "3.12")


@pytest.mark.parametrize(
    "overrides, why",
    [
        ({"locked": False}, "not uv-locked: the other ladders are shell strings"),
        ({"own_venv": True}, "already provisioned"),
        ({"checkout_venv": False}, "a cold checkout: nothing says the uv cache is warm"),
        ({"uv": None}, "no uv on PATH"),
        ({"install_command": "make dev && make db"}, "needs a shell: not run inside worktree add"),
    ],
)
def test_every_other_shape_is_left_to_the_provision_verb(overrides, why):
    assert _facts(**overrides).command() == (), why


def test_a_plain_install_command_is_run_as_argv_on_this_interpreter():
    """carameli's is `python scripts/bootstrap.py`: stdlib, idempotent, uv underneath.
    Refusing every manifest command as "a shell string" left every carameli worktree
    with no `.venv`. One with no shell syntax needs no shell, so it runs as argv -- on
    the interpreter running this hook, since that one certainly exists."""
    facts = _facts(locked=False, install_command="python scripts/bootstrap.py")
    assert facts.command() == (sys.executable, "scripts/bootstrap.py")
    assert _facts(locked=False, install_command="npm ci").command() == ("npm", "ci")
    assert _facts(install_command="python x.py", own_venv=True).command() == ()


@pytest.mark.parametrize(
    "command, argv",
    [
        ("python scripts/bootstrap.py", (sys.executable, "scripts/bootstrap.py")),
        ("uv sync --frozen", ("uv", "sync", "--frozen")),
        ("make dev && make db", ()),
        ("npm ci | tee log", ()),
        ("python scripts\\bootstrap.py", ()),  # a backslash is shell-or-path ambiguity
        ('python -c "print(1)"', ()),
        ("   ", ()),
    ],
)
def test_plain_argv_takes_only_what_needs_no_shell(command, argv):
    assert wt_env.plain_argv(command) == argv


@pytest.mark.parametrize(
    "overrides, gap",
    [
        ({"uv": None}, "uv is not on PATH"),
        ({"locked": False, "install_command": "make dev && make db"}, "needs a shell"),
        ({"own_venv": True}, ""),
        ({"checkout_venv": False}, ""),
        ({"locked": False}, ""),
        ({}, ""),
    ],
)
def test_a_tree_left_unprovisioned_for_a_fixable_reason_says_so(overrides, gap):
    """A cold checkout or a project with nothing to install is left alone on purpose;
    a missing `uv` or a command the hook cannot run is a gap to close, not to skip."""
    found = _facts(**overrides).gap()
    assert (gap in found) if gap else found == ""


def test_the_facts_are_read_off_disk(tmp_path):
    here, checkout = tmp_path / "wt", tmp_path / "co"
    here.mkdir()
    checkout.mkdir()
    (here / "uv.lock").write_text("", encoding="utf-8")
    (checkout / ".venv").mkdir()
    facts = wt_env.Toolchain.observe(here, checkout, uv="C:/tools/uv.exe")
    assert (facts.locked, facts.own_venv, facts.checkout_venv) == (True, False, True)
    assert facts.command()[0] == "C:/tools/uv.exe"


HARNESS_CONFIG_SRC = Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "harness_config.py"


def _vendored(tree: Path, manifest: str) -> Path:
    """A tree carrying the harness, the way a consumer's worktree does."""
    hooks = tree / "scripts" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copy(HARNESS_CONFIG_SRC, hooks / "harness_config.py")
    (tree / ".devkit.toml").write_text(manifest, encoding="utf-8")
    return tree


def test_the_pin_is_read_through_the_trees_own_vendored_harness_config(tmp_path):
    """This hook is installed machine-wide with no repo of its own, so a project's
    `[python]` table is read by the reader that ships beside it -- one copy of the
    defaults, not a TOML parse of our own."""
    tree = _vendored(tmp_path, '[python]\nversion = "3.12"\n')
    assert wt_env.manifest_python(tree) == ("", "3.12")


def test_a_tree_without_a_readable_harness_is_unpinned_rather_than_an_error(tmp_path):
    assert wt_env.manifest_python(tmp_path) == ("", "")
    broken = tmp_path / "broken" / "scripts" / "hooks"
    broken.mkdir(parents=True)
    (broken / "harness_config.py").write_text("def load(root:\n", encoding="utf-8")
    assert wt_env.manifest_python(tmp_path / "broken") == ("", "")
    stale = tmp_path / "stale" / "scripts" / "hooks"
    stale.mkdir(parents=True)
    (stale / "harness_config.py").write_text("def load(root):\n    return object()\n")
    assert wt_env.manifest_python(tmp_path / "stale") == ("", "")


class _Run:
    """A fake `subprocess.run` that records the call and answers as told."""

    def __init__(self, returncode: int = 0, stderr: str = "", raising: BaseException | None = None):
        self.calls: list[tuple[list[str], dict]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.raising = raising

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.raising is not None:
            raise self.raising
        return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)


def _provisionable(tmp_path: Path) -> tuple[Path, Path]:
    """A uv-locked project whose checkout is provisioned, and a fresh worktree of it."""
    checkout = _repo(tmp_path / "proj", compose=False)
    (checkout / ".venv").mkdir()
    tree = _worktree(checkout, tmp_path / "wt")
    (tree / "uv.lock").write_text("", encoding="utf-8")
    return checkout, tree


def test_the_sync_runs_in_the_worktree_and_says_so(tmp_path):
    checkout, tree = _provisionable(tmp_path)
    run = _Run()
    line = wt_env.provision(tree, checkout, runner=run, environ={}, uv="uv")
    [(argv, kwargs)] = run.calls
    assert argv == ["uv", "sync", "--all-extras", "--all-groups"]
    assert Path(kwargs["cwd"]) == tree
    assert kwargs["timeout"] == wt_env.PROVISION_TIMEOUT
    assert line.startswith("devkit: .venv provisioned by `uv sync")


def test_a_failed_sync_relays_its_tail_and_the_command_to_rerun(tmp_path):
    checkout, tree = _provisionable(tmp_path)
    run = _Run(1, stderr="resolving\nerror: no index\n")
    line = wt_env.provision(tree, checkout, runner=run, environ={}, uv="uv")
    assert "failed" in line
    assert "error: no index" in line
    assert "uv sync --all-extras --all-groups" in line


class _Syncing(_Run):
    """A `uv sync` that creates the interpreter before it resolves anything, as the real
    one does -- so a failure still leaves `.venv/Scripts/python.exe` behind."""

    def __call__(self, argv, **kwargs):
        (Path(kwargs["cwd"]) / ".venv" / "Scripts").mkdir(parents=True, exist_ok=True)
        (Path(kwargs["cwd"]) / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
        return super().__call__(argv, **kwargs)


def test_a_venv_a_failed_sync_left_behind_is_not_a_provisioned_tree(tmp_path):
    """c1391297: judged by `.venv` being there, a failed sync provisioned the tree for
    good -- every later hook saw `own_venv` and ran nothing, and a sweep ran `uv sync` by
    hand. Only a provision that succeeded marks the tree, and a retry clears the mark."""
    checkout, tree = _provisionable(tmp_path)
    wt_env.provision(tree, checkout, runner=_Syncing(1, "error: no index"), environ={}, uv="uv")
    assert (tree / ".venv" / "Scripts" / "python.exe").is_file()
    assert not (tree / wt_env.PROVISIONED).exists()
    assert wt_env.Toolchain.observe(tree, checkout, uv="uv").own_venv is False
    assert wt_env.is_unprovisioned_tree_update(["1", "0"], tree) is True
    retry = _Syncing()
    assert "provisioned by" in wt_env.provision(tree, checkout, runner=retry, environ={}, uv="uv")
    assert len(retry.calls) == 1, "the half-built .venv did not stop the retry"
    assert wt_env.Toolchain.observe(tree, checkout, uv="uv").own_venv is True
    assert wt_env.is_unprovisioned_tree_update(["1", "0"], tree) is False
    # A later failure takes the mark back rather than leaving the last success standing.
    wt_env.mark_provisioned(tree, False)
    assert not (tree / wt_env.PROVISIONED).exists()


def test_a_successful_command_that_made_no_venv_is_not_marked(tmp_path):
    """The mark lives in `.venv`; creating that directory to hold it would be the empty
    `.venv` this exists to stop reading as provisioned."""
    checkout, tree = _provisionable(tmp_path)
    wt_env.provision(tree, checkout, runner=_Run(), environ={}, uv="uv")
    assert not (tree / ".venv").exists()


ERESOLVE_TAIL = (
    "npm error code ERESOLVE\n"
    "npm error ERESOLVE unable to resolve dependency tree\n"
    "npm error For a full report see:\n"
    "npm error C:\\npm-cache\\_logs\\2026-10-11T02_35_18_014Z-eresolve-report.txt\n"
    "npm error A complete log of this run can be found in: C:\\npm-cache\\_logs\\x-debug-0.log\n"
)


def test_a_tree_whose_own_dependencies_do_not_resolve_leaves_no_harness_friction(tmp_path):
    """05cedf4b/e155cd23: carameli's test-env branch asked for vitest ^5 beside
    @vitest/ui ^4, and npm's ERESOLVE became two devkit ledger groups though the PR's own
    gate failed on that install and its fixer had already fixed it. The manifest is the
    project's, so the line says so and the friction file is left alone."""
    checkout, tree = _provisionable(tmp_path)
    line = wt_env.provision(
        tree, checkout, runner=_Run(1, stderr=ERESOLVE_TAIL), environ={}, uv="uv"
    )
    assert "own dependencies do not resolve" in line
    assert "npm error code ERESOLVE" in line
    assert not (tree / wt_env.FRICTION_FILE).exists()
    assert not (tree / wt_env.PROVISIONED).exists(), "the next update still retries"


def test_unresolvable_names_each_resolvers_conflict_and_nothing_else():
    assert wt_env.unresolvable(ERESOLVE_TAIL) == "npm error code ERESOLVE"
    assert wt_env.unresolvable(
        "", "x\n  \N{MULTIPLICATION SIGN} No solution found when resolving dependencies:\n"
    )
    assert wt_env.unresolvable(b"ERROR: ResolutionImpossible: for help visit\n")
    assert wt_env.unresolvable(None, "npm error A complete log ... eresolve-report.txt")
    assert wt_env.unresolvable("error: no index\n", "npm error code ENOTFOUND", None) == ""


def test_a_failure_or_a_gap_is_left_as_the_trees_friction_for_the_pass_to_file(tmp_path):
    """The hook's only report was a line inside `git worktree add`, which `claude
    --worktree` swallows -- so a tree came up with no `.venv` and nothing anywhere said
    why. The tree's friction file is what the fix pass files on the ledger."""
    checkout, tree = _provisionable(tmp_path)
    wt_env.provision(
        tree, checkout, runner=_Run(1, stderr="error: no index\n"), environ={}, uv="uv"
    )
    friction = (tree / wt_env.FRICTION_FILE).read_text(encoding="utf-8")
    assert friction.startswith("- devkit's worktree hook left this worktree unprovisioned: ")
    assert "error: no index" in friction
    other = _worktree(checkout, tmp_path / "wt2", "topic-2")
    (other / "uv.lock").write_text("", encoding="utf-8")
    line = wt_env.provision(other, checkout, runner=_Run(), environ={}, uv="")
    assert "uv is not on PATH" in line
    assert "uv is not on PATH" in (other / wt_env.FRICTION_FILE).read_text(encoding="utf-8")
    fine = _worktree(checkout, tmp_path / "wt3", "topic-3")
    (fine / "uv.lock").write_text("", encoding="utf-8")
    wt_env.provision(fine, checkout, runner=_Run(), environ={}, uv="uv")
    assert not (fine / wt_env.FRICTION_FILE).exists()


def test_the_friction_file_is_the_one_the_pass_reads():
    """Installed alone into `~/.devkit/git-hooks`, the hook cannot import the pass."""
    assert wt_env.FRICTION_FILE == load_script("scripts/fix_reports.py").FRICTION_FILE


def test_a_sync_that_hangs_or_cannot_start_is_named_not_waited_for(tmp_path):
    """The timeout is for the day the network is gone: `git worktree add` still
    returns, and the line says what to run once it is back."""
    checkout, tree = _provisionable(tmp_path)
    hang = subprocess.TimeoutExpired(cmd="uv", timeout=1)
    line = wt_env.provision(tree, checkout, runner=_Run(raising=hang), environ={}, uv="uv")
    assert "did not finish" in line and "by hand" in line
    assert "last said" not in line, "nothing said, nothing quoted"
    # de16c769: on 2026-12-18 a sync on desktop-b9fc8vp said nothing in 600 s while every
    # job on that PC ran five to twenty times its usual length. uv names a held lock at
    # once at this level (checked on 0.13.16), so silence rules a lock out, and says so.
    assert wt_env.SILENT_SYNC in line
    waited = subprocess.TimeoutExpired(
        cmd="uv", timeout=1, stderr="Resolved 31 packages\nWaiting to acquire lock for `cache`\n"
    )
    line = wt_env.provision(tree, checkout, runner=_Run(raising=waited), environ={}, uv="uv")
    assert "(it last said: Waiting to acquire lock for `cache`)" in line, line
    assert wt_env.SILENT_SYNC not in line
    gone = _Run(raising=FileNotFoundError("uv"))
    assert "could not run" in wt_env.provision(tree, checkout, runner=gone, environ={}, uv="uv")


def test_the_sync_runs_at_a_log_level_where_uv_names_the_lock_it_waits_on(tmp_path, monkeypatch):
    """4cbc6b0e: a sync killed at 600 s twice "last said: Resolved 26 packages", because
    uv waits on a held lock without a word at its default level -- the quote the last fix
    added could never name the lock it was added to name."""
    checkout, tree = _provisionable(tmp_path)
    monkeypatch.delenv(wt_env.UV_LOG_VAR, raising=False)
    run = _Run()
    wt_env.provision(tree, checkout, runner=run, environ={}, uv="uv")
    assert run.calls[0][1]["env"][wt_env.UV_LOG_VAR] == "info"
    assert wt_env.uv_env({"RUST_LOG": "debug", "X": "1"}) == {"RUST_LOG": "debug", "X": "1"}


def test_a_plain_install_command_keeps_the_inherited_environment(tmp_path, monkeypatch):
    checkout, tree = _provisionable(tmp_path)
    monkeypatch.setattr(
        wt_env, "manifest_python", lambda _here: ("python scripts/bootstrap.py", "")
    )
    run = _Run()
    wt_env.provision(tree, checkout, runner=run, environ={}, uv="uv")
    assert run.calls and run.calls[0][1]["env"] is None


def _hold_lock(handle) -> None:
    """Take the exclusive lock uv takes on a file: `LockFileEx` on Windows, `flock` elsewhere.

    By `os.name`, the host's own answer: the lock is taken against the real uv on this
    machine, so a faked `sys.platform` reached for `fcntl` on Windows. `Any`, because
    mypy narrows only on `sys.platform` and would check each module on the other OS."""
    if os.name == "nt":
        msvcrt: Any = importlib.import_module("msvcrt")
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl: Any = importlib.import_module("fcntl")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_uv_at_info_names_a_held_venv_lock(tmp_path):
    """The premise, against the real uv the gate and this machine both run: silent at its
    default level while a lock is held, and naming that lock at `info`."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "probe"\nversion = "0"\nrequires-python = ">=3.12"\n', encoding="utf-8"
    )
    argv = ["uv", "sync", "--offline", "--no-python-downloads"]
    assert subprocess.run(argv, cwd=tmp_path, capture_output=True, check=False).returncode == 0
    env = {k: v for k, v in os.environ.items() if k.upper() not in {"RUST_LOG", "UV_LOCK_TIMEOUT"}}
    with (tmp_path / ".venv" / ".lock").open("r+b") as held:
        _hold_lock(held)
        quiet = subprocess.run(
            argv,
            cwd=tmp_path,
            env={**env, "UV_LOCK_TIMEOUT": "2"},
            capture_output=True,
            text=True,
            check=False,
        )
        named = subprocess.run(
            argv,
            cwd=tmp_path,
            env=wt_env.uv_env({**env, "UV_LOCK_TIMEOUT": "2"}),
            capture_output=True,
            text=True,
            check=False,
        )
    assert "lock" not in quiet.stderr.lower()
    assert "Waiting to acquire exclusive lock for `.venv`" in named.stderr


def test_the_opt_out_runs_nothing(tmp_path):
    checkout, tree = _provisionable(tmp_path)
    run = _Run()
    off = {wt_env.SKIP_PROVISION_VAR: "1"}
    assert wt_env.provision(tree, checkout, runner=run, environ=off, uv="uv") == ""
    assert run.calls == []


def test_a_checkout_without_a_venv_gets_no_sync_at_worktree_time(tmp_path):
    """The cold path. Without the checkout's `.venv` nothing says this machine has the
    project's uv cache, and a cold sync inside `git worktree add` is minutes;
    `ship.py --preflight` still names the command for whoever can spend them."""
    checkout = _repo(tmp_path / "proj", compose=False)
    tree = _worktree(checkout, tmp_path / "wt")
    (tree / "uv.lock").write_text("", encoding="utf-8")
    run = _Run()
    assert wt_env.provision(tree, checkout, runner=run, environ={}, uv="uv") == ""
    assert run.calls == []


def test_the_sync_is_announced_before_it_runs(tmp_path, capsys):
    """1be306c4: a cold `uv sync` ran 582 s inside `git worktree add` and printed only its
    result, so nobody watching could tell a slow sync from a hung one. The line naming
    what runs, and where, is out before the command starts."""
    checkout, tree = _provisionable(tmp_path)
    seen: list[str] = []

    class _Watching(_Run):
        def __call__(self, argv, **kwargs):
            seen.append(capsys.readouterr().out)
            return super().__call__(argv, **kwargs)

    wt_env.provision(tree, checkout, runner=_Watching(), environ={}, uv="uv")
    assert "uv sync --all-extras --all-groups" in seen[0]
    assert str(tree) in seen[0]


def test_a_long_command_says_it_is_still_running_and_keeps_its_output():
    said: list[str] = []
    done = wt_env.run_reporting(
        [sys.executable, "-c", "import time; time.sleep(0.8); print('ok')"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        interval=0.1,
        say=said.append,
    )
    assert done.returncode == 0
    assert done.stdout.strip() == "ok"
    assert said, "no heartbeat while the command ran"
    assert all("still running after" in line for line in said)


def test_a_command_past_its_timeout_is_killed_and_raises_as_run_does():
    """88de458c: and with what it had said by then, which the provision line quotes."""
    said = (
        "import sys, time; print('waiting on a lock', file=sys.stderr, flush=True); time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired) as stopped:
        wt_env.run_reporting(
            [sys.executable, "-c", said],
            capture_output=True,
            text=True,
            timeout=2,
            interval=0.1,
            say=lambda _line: None,
        )
    assert wt_env.last_said(stopped.value.stderr, stopped.value.output) == "waiting on a lock"


def test_last_said_is_the_last_line_of_the_first_stream_with_any():
    assert wt_env.last_said(None, b"a\nb\n\n") == "b"
    assert wt_env.last_said("x\ny", "z") == "y"
    assert wt_env.last_said(None, "") == ""


def test_a_failed_command_under_check_raises_as_run_does():
    with pytest.raises(subprocess.CalledProcessError):
        wt_env.run_reporting([sys.executable, "-c", "raise SystemExit(3)"], check=True)


def test_the_hooks_spawn_through_the_heartbeat_runner():
    """A runner the tests can replace, defaulting to the one that reports while it waits."""
    for hook in (wt_env.main, wt_env.index_change_main, wt_env.provision):
        assert inspect.signature(hook).parameters["runner"].default is wt_env.run_reporting


# --- only a tree an agent tier cut is provisioned (9d690d5a) ---------------------


def _tier_path(tier, anchor: Path, name: str = "topic") -> Path:
    return anchor.joinpath(*tier.segments, *(["0a1b2c"] * (tier.depth - 1)), name)


def test_the_tier_shapes_are_worktree_tiers_own():
    """Installed alone into `~/.devkit/git-hooks`, the hook cannot import
    `worktree_tiers`, so it keeps a copy of the shapes and this holds the two equal."""
    assert wt_env.AGENT_TIERS == tuple(
        (tier.segments, tier.depth, tier.home_env, tier.home_default)
        for tier in worktree_tiers.ALL_TIERS
    )


@pytest.mark.parametrize("tier", worktree_tiers.ALL_TIERS, ids=lambda tier: tier.agent)
def test_a_tree_in_any_agent_tier_is_one_to_provision(tmp_path, tier):
    anchor = tmp_path / "anchor"
    env = {tier.home_env: str(anchor)} if tier.home_env else {}
    assert wt_env.agent_tree(_tier_path(tier, anchor), env) is True


def test_a_scratch_tree_matches_no_tier(tmp_path):
    assert wt_env.agent_tree(tmp_path / "scratch", {}) is False
    elsewhere = {"CODEX_HOME": str(tmp_path / "codex")}
    assert wt_env.agent_tree(tmp_path / "worktrees" / "0a1b2c" / "x", elsewhere) is False
    assert wt_env.agent_tree(tmp_path / "codex" / "worktrees" / "0a1b2c" / "x", elsewhere)


def test_a_scratch_worktree_is_named_but_not_provisioned(tmp_path, monkeypatch, capsys):
    """9d690d5a: a throwaway `git worktree add --detach <tmp> HEAD`, cut for a pre-merge
    test baseline, ran a 236 s `uv sync` that blew its caller's timeout, and the `.venv`
    it left made `git worktree remove --force` fail. A tree no agent tier cut is nobody's
    workplace; its compose name still applies, since that guards the checkout's volumes."""
    checkout = _repo(tmp_path / "carameli")
    (checkout / ".venv").mkdir()
    tree = tmp_path / "scratch"
    _git(checkout, "worktree", "add", "--quiet", "--detach", str(tree), "HEAD")
    (tree / "uv.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(wt_env.shutil, "which", lambda name: "uv")
    run = _Run()
    assert wt_env.main([NULL40, REAL, "1"], root=tree, runner=run, environ={}) == 0
    assert wt_env.index_change_main(["1", "0"], root=tree, runner=run, environ={}) == 0
    out = capsys.readouterr().out
    assert run.calls == []
    assert "COMPOSE_PROJECT_NAME=carameli-scratch" in out
    assert "not provisioned" in out and "worktree.py provision" in out
    assert not (tree / wt_env.FRICTION_FILE).exists()


def test_main_provisions_the_tree_alongside_naming_its_stack(tmp_path, monkeypatch, capsys):
    """One hook, two lines: the compose name and the venv, each only when its own
    conditions hold, and neither able to stop the other."""
    checkout = _repo(tmp_path / "carameli")
    (checkout / ".venv").mkdir()
    tree = _worktree(checkout, checkout / ".claude" / "worktrees" / "wt")
    (tree / "uv.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(wt_env.shutil, "which", lambda name: "uv")
    run = _Run()
    assert wt_env.main([NULL40, REAL, "1"], root=tree, runner=run, environ={}) == 0
    out = capsys.readouterr().out
    assert "COMPOSE_PROJECT_NAME=carameli-wt" in out
    assert ".venv provisioned" in out
    assert len(run.calls) == 1


# --- the sibling a path source names -------------------------------------------


def _with_sibling_source(tmp_path: Path, sibling: bool = True) -> tuple[Path, Path, Path]:
    """ibkr_trader's shape: a checkout whose `pyproject.toml` builds `../data-lake`, the
    sibling repo beside it, and a Claude worktree two levels down where `..` is not it."""
    lake = _repo(tmp_path / "data-lake", compose=False) if sibling else tmp_path / "data-lake"
    checkout = _repo(tmp_path / "ibkr", compose=False)
    (checkout / "pyproject.toml").write_text(
        '[tool.uv.sources]\ndata-lake = { path = "../data-lake", editable = true }\n'
        'other = { index = "pypi" }\n',
        encoding="utf-8",
    )
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-qm", "path source")
    tree = _worktree(checkout, checkout / ".claude" / "worktrees" / "task")
    return lake, checkout, tree


def _hookless(argv, **kwargs):
    """The nested `worktree add`, kept off this machine's installed hooks."""
    return subprocess.run([argv[0], "-c", "core.hooksPath=.nohooks", *argv[1:]], **kwargs)


def test_path_sources_are_the_ones_that_climb_out_of_the_tree(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.uv.sources]\n"
        'a = { path = "../a" }\n'
        "b = [{ path = '..\\b', marker = \"sys_platform == 'win32'\" }, { index = \"x\" }]\n"
        'inside = { path = "libs/c" }\n'
        'git = { git = "https://example.invalid/r" }\n',
        encoding="utf-8",
    )
    assert wt_env.path_sources(tmp_path) == ["../a", r"..\b"]
    (tmp_path / "pyproject.toml").write_text("not = [toml", encoding="utf-8")
    assert wt_env.path_sources(tmp_path) == []
    assert wt_env.path_sources(tmp_path / "missing") == []


def test_a_missing_sibling_is_cut_as_a_detached_tree_of_the_repo_beside_the_checkout(tmp_path):
    """8a26c739: every ibkr worktree failed `uv sync` on `Distribution not found at
    .claude/worktrees/data-lake`, and nothing created it."""
    lake, checkout, tree = _with_sibling_source(tmp_path)
    seen: list[dict] = []

    def run(argv, **kwargs):
        seen.append(kwargs["env"])
        return _hookless(argv, **kwargs)

    # The caller's real environment, minus the opt-out: on POSIX `subprocess` finds `git`
    # through the *child's* PATH, so a stub environment cuts nothing on Linux while
    # Windows, which searches the parent's, passes it.
    caller = {k: v for k, v in os.environ.items() if k != wt_env.SKIP_PROVISION_VAR}
    [line] = wt_env.link_path_sources(tree, checkout, runner=run, environ=caller)
    target = checkout / ".claude" / "worktrees" / "data-lake"
    assert (target / ".gitignore").is_file(), line
    assert "detached data-lake at HEAD" in line
    head = _git(target, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    assert head == "HEAD", "detached, so no branch of the sibling is held by it"
    assert _git(lake, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    # The nested `worktree add` fires this hook again; it must not sync the sibling too.
    assert seen[0][wt_env.SKIP_PROVISION_VAR] == "1"
    assert wt_env.SKIP_PROVISION_VAR not in caller, "set on a copy, not the caller's mapping"
    # A second worktree of the tier resolves the same `..`: nothing more to cut.
    assert wt_env.link_path_sources(tree, checkout, runner=run) == []


def test_the_hooks_own_git_dir_does_not_aim_the_sibling_cut_at_the_checkout(tmp_path):
    """6e056a10: git runs `post-checkout` for `worktree add` with `GIT_DIR` and
    `GIT_WORK_TREE` naming the new tree, which outrank `-C`, so `../data-lake` was cut
    as a detached *ibkr_trader* worktree and `uv sync` refused its package name."""
    lake, checkout, tree = _with_sibling_source(tmp_path)
    gitdir = _git(tree, "rev-parse", "--path-format=absolute", "--git-dir").stdout.strip()
    caller = {k: v for k, v in os.environ.items() if k != wt_env.SKIP_PROVISION_VAR}
    caller.update(GIT_DIR=gitdir, GIT_WORK_TREE=str(tree), GIT_INDEX_FILE=gitdir + "/index")
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless, environ=caller)
    target = checkout / ".claude" / "worktrees" / "data-lake"
    common = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    assert Path(common.stdout.strip()) == lake / ".git", line
    assert "GIT_DIR" not in wt_env.git_env(caller) and "GIT_WORK_TREE" not in wt_env.git_env(caller)
    assert wt_env.git_env({"PATH": "p", "GIT_DIR": "x"})["PATH"] == "p"


def _cut_sibling(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    lake, checkout, tree = _with_sibling_source(tmp_path)
    wt_env.link_path_sources(tree, checkout, runner=_hookless)
    return lake, checkout, tree, checkout / ".claude" / "worktrees" / "data-lake"


def _advance_lake(lake: Path) -> str:
    (lake / "new.txt").write_text("x\n", encoding="utf-8")
    _git(lake, "add", "-A")
    _git(lake, "commit", "-qm", "advance")
    return _git(lake, "rev-parse", "HEAD").stdout.strip()


def test_a_sibling_tree_already_there_is_moved_to_the_ref_it_was_cut_at(tmp_path):
    """2e681e63: the shared `.claude/worktrees/data-lake` was cut once and never moved,
    so ibkr's `uv lock --check` read data-lake metadata weeks behind main."""
    lake, checkout, tree, target = _cut_sibling(tmp_path)
    new = _advance_lake(lake)
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == new, line
    assert "moved" in line and new[:7] in line
    assert wt_env.link_path_sources(tree, checkout, runner=_hookless) == [], "now current"
    env = wt_env.git_env(os.environ)
    assert wt_env.advance_sibling(target, lake, "HEAD", env) == ""
    assert wt_env.advance_sibling(target, lake, "no-such-ref", env) == "", "nothing to move to"
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == new


def test_a_sibling_a_run_in_another_tree_holds_at_another_pin_is_not_moved(tmp_path):
    """d32ffcc2: the #116 fixer's `worktree.py provision` moved the shared data-lake
    d32d4d5 -> c0aa963 while the #123 fixer was checking its lock against d32d4d5."""
    lake, checkout, tree, target = _cut_sibling(tmp_path)
    old = _git(target, "rev-parse", "HEAD").stdout.strip()
    _advance_lake(lake)
    pins = wt_env.sibling_pins()
    # The parent of this test process: alive, and not this run.
    other = pins.hold(pins.lease_dir(target), old, tmp_path / "tree-123", os.getppid())
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert wt_env.held([line]) and "tree-123" in line, line
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == old
    pins.release(other)
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert "moved" in line and not wt_env.held([line])
    mine = pins.lease_dir(target) / f"{os.getpid()}{pins.LEASE_SUFFIX}"
    assert mine.read_text(encoding="utf-8").splitlines()[1] == str(tree), "leased for the tree"


def test_the_lease_module_is_found_in_devkit_and_beside_the_installed_hook(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "sibling_pins", raising=False)
    found = wt_env.sibling_pins()
    assert found is not None and Path(found.__file__).name == "sibling_pins.py"
    installed = tmp_path / "hooks"
    installed.mkdir()
    shutil.copy(REPO_ROOT / "scripts" / "worktree_env.py", installed / "devkit_worktree_env.py")
    hook = load_script(str(installed / "devkit_worktree_env.py"))
    monkeypatch.delitem(sys.modules, "sibling_pins", raising=False)
    assert hook.sibling_pins() is None, "neither copy: the move runs unguarded, as before"
    shutil.copy(
        REPO_ROOT / "scripts" / "hooks" / "sibling_pins.py", installed / "devkit_sibling_pins.py"
    )
    assert Path(hook.sibling_pins().__file__) == installed / "devkit_sibling_pins.py"
    monkeypatch.delitem(sys.modules, "sibling_pins", raising=False)


def test_the_hook_does_not_sync_a_tree_whose_sibling_another_run_holds(tmp_path, monkeypatch):
    held = f"devkit: data-lake {wt_env.HELD} a run in tree-123 (pid 9)"
    monkeypatch.setattr(wt_env, "checkout_of", lambda here: tmp_path / "main")
    monkeypatch.setattr(wt_env, "name_compose_project", lambda here, checkout: "")
    monkeypatch.setattr(wt_env, "agent_tree", lambda here, environ: True)
    monkeypatch.setattr(wt_env, "link_path_sources", lambda *a, **k: [held])
    monkeypatch.setattr(wt_env, "provision", lambda *a, **k: pytest.fail("synced"))
    assert wt_env._set_up(tmp_path / "tree", None, {}) == 0


PR_GATE = """\
jobs:
  test:
    steps:
      - name: Checkout ibkr_trader
        uses: actions/checkout@v7
        with:
          path: ibkr_trader
      - name: Checkout data-lake
        uses: actions/checkout@v7
        with:
          repository: alexandrec90/data-lake
          ref: {ref}  # the commit uv.lock was resolved against
          path: data-lake
"""


def _pin(tree: Path, ref: str, name: str = "pr-gate.yml", text: str = PR_GATE) -> None:
    workflows = tree / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / name).write_text(text.replace("{ref}", ref), encoding="utf-8")


@pytest.mark.parametrize(
    "module",
    [wt_env, load_script("scripts/hooks/toolchain.py")],
    ids=["worktree_env-cuts-the-sibling", "vendored-toolchain-re-checks-it"],
)
def test_the_pin_is_the_ref_the_trees_own_gate_checks_the_sibling_out_at(tmp_path, module):
    """Both readers, held to one answer: the git hook cuts the sibling at the pin and is
    installed alone, so it cannot import the vendored `toolchain.pinned_ref` every runner
    re-checks the pin with (0db0d931, 941b7470)."""
    pinned_ref = module.pinned_ref
    sha = "4305" * 10  # a full commit sha's shape, without the entropy detect-secrets flags
    assert pinned_ref(tmp_path, "data-lake") == "", "no workflows: no pin"
    _pin(tmp_path, f'"{sha}"')
    assert pinned_ref(tmp_path, "data-lake") == sha, "quotes and a comment are not the ref"
    assert pinned_ref(tmp_path, "Data-Lake") == sha
    assert pinned_ref(tmp_path, "other") == "", "another repo's step is not its pin"
    # The PR gate outranks a nightly that tracks the default branch on purpose.
    _pin(tmp_path, "main", name="nightly.yml")
    assert pinned_ref(tmp_path, "data-lake") == sha
    # A step with no `ref:`, or an expression, pins nothing.
    _pin(tmp_path, "${{ inputs.ref }}")
    assert pinned_ref(tmp_path, "data-lake") == "main", "the nightly's, now the only one"
    unpinned = PR_GATE.replace(
        "          ref: {ref}  # the commit uv.lock was resolved against\n", ""
    )
    _pin(tmp_path, "x", text=unpinned)
    (tmp_path / ".github" / "workflows" / "nightly.yml").unlink()
    assert pinned_ref(tmp_path, "data-lake") == ""


def test_a_sibling_is_cut_and_moved_at_the_ref_the_trees_gate_pins(tmp_path):
    """b0b2f7d7: ibkr_trader's gate pins data-lake to a commit and the sibling was cut at
    data-lake's main, which had retired a module the pin still had -- the session's tests
    failed on an import CI never saw, and `uv sync` relocked ibkr's `uv.lock`."""
    lake, checkout, tree = _with_sibling_source(tmp_path)
    pinned = _git(lake, "rev-parse", "HEAD").stdout.strip()
    _advance_lake(lake)
    _pin(tree, pinned)
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    target = checkout / ".claude" / "worktrees" / "data-lake"
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == pinned, line
    # A shared sibling that was cut at main is moved back to the pin, and then left there.
    _git(target, "checkout", "-q", "--detach", "main")
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == pinned, line
    assert wt_env.link_path_sources(tree, checkout, runner=_hookless) == []


def test_a_pin_the_sibling_repo_lacks_is_named_and_the_default_branch_used(tmp_path):
    lake, checkout, tree = _with_sibling_source(tmp_path)
    _pin(tree, "f" * 40)
    lines = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert any(f"pins data-lake to {'f' * 40}" in line for line in lines), lines
    target = checkout / ".claude" / "worktrees" / "data-lake"
    head = _git(lake, "rev-parse", "HEAD").stdout.strip()
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == head


def test_a_branch_pin_resolves_to_its_remote_tracking_ref_first(tmp_path):
    lake = _repo(tmp_path / "lake", compose=False)
    env = wt_env.git_env(os.environ)
    assert wt_env.resolve_pin(lake, "main", env) == "main", "no remote: the local branch"
    _git(lake, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert wt_env.resolve_pin(lake, "main", env) == "origin/main"
    assert wt_env.resolve_pin(lake, "no-such-ref", env) == ""


def test_a_sibling_tree_holding_work_is_never_moved(tmp_path):
    lake, checkout, tree, target = _cut_sibling(tmp_path)
    old = _git(target, "rev-parse", "HEAD").stdout.strip()
    _advance_lake(lake)
    (target / ".gitignore").write_text("edited\n", encoding="utf-8")
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert "local changes" in line
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == old
    _git(target, "checkout", "-q", "--", ".gitignore")
    _git(target, "checkout", "-q", "-b", "task")
    assert wt_env.link_path_sources(tree, checkout, runner=_hookless) == [], "a task's branch"
    assert _git(target, "rev-parse", "HEAD").stdout.strip() == old


def test_a_sibling_path_holding_another_repo_is_named_not_moved(tmp_path):
    _lake, checkout, tree = _with_sibling_source(tmp_path)
    _repo(checkout / ".claude" / "worktrees" / "data-lake", compose=False)
    [line] = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert "is not a worktree of" in line


def _dir_link(link: Path, aimed: Path) -> None:
    """A junction on Windows, as the one d2e29fee found, which needs no privilege there."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(aimed), str(link))
    else:
        link.symlink_to(aimed, target_is_directory=True)


def test_a_link_to_a_reaped_box_at_the_sibling_path_is_replaced_by_a_cut(tmp_path):
    """d2e29fee: `.worktrees/data-lake` was a junction to a reaped box, so `exists()`
    read the sibling as missing and `worktree add` refused the path as already there."""
    _lake, checkout, tree = _with_sibling_source(tmp_path)
    reaped = tmp_path / "data-lake--reaped"
    reaped.mkdir()
    target = checkout / ".claude" / "worktrees" / "data-lake"
    _dir_link(target, reaped)
    reaped.rmdir()
    lines = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert any(line.startswith(f"devkit: removed {target}") for line in lines), lines
    assert (target / ".gitignore").is_file(), lines
    assert reaped.exists() is False and tmp_path.exists(), "only the link went"


def test_a_link_to_the_sibling_checkout_itself_is_replaced_by_a_detached_cut(tmp_path):
    """f9dbfb12: ibkr's `.claude/worktrees/data-lake` was a junction to `../data-lake`,
    whose `main` read as a task's branch, so every tree built against the static checkout."""
    lake, checkout, tree = _with_sibling_source(tmp_path)
    target = checkout / ".claude" / "worktrees" / "data-lake"
    _dir_link(target, lake)
    lines = wt_env.link_path_sources(tree, checkout, runner=_hookless)
    assert any(line.startswith(f"devkit: removed {target}") for line in lines), lines
    assert not wt_env.os.path.islink(target), lines
    assert _git(target, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "HEAD", "detached"
    assert (lake / ".git").is_dir(), "only the link went"


def test_only_a_link_to_the_sibling_checkout_is_cleared_as_one(tmp_path):
    lake = tmp_path / "lake"
    lake.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    assert wt_env.clear_checkout_link(lake, lake) == "", "the checkout itself is no link"
    link = tmp_path / "link"
    _dir_link(link, other)
    assert wt_env.clear_checkout_link(link, lake) == "", "a link to some other directory"
    assert wt_env.clear_checkout_link(tmp_path / "absent", lake) == ""


def test_only_a_link_to_nothing_is_cleared(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    (live / "kept.txt").write_text("x\n", encoding="utf-8")
    assert wt_env.clear_dead_link(live) == "", "a real directory"
    assert wt_env.clear_dead_link(tmp_path / "absent") == "", "nothing there at all"
    link = tmp_path / "link"
    _dir_link(link, live)
    assert wt_env.clear_dead_link(link) == "", "a link whose target is there"
    assert (link / "kept.txt").is_file()


def test_a_dead_link_that_will_not_go_is_named(tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    link = tmp_path / "link"
    _dir_link(link, gone)
    gone.rmdir()

    def refuse(path):
        raise PermissionError("in use")

    monkeypatch.setattr(wt_env.os, "unlink", refuse)
    monkeypatch.setattr(wt_env.os, "rmdir", refuse)
    line = wt_env.clear_dead_link(link)
    assert "which is gone, and stays (in use)" in line


def test_no_sibling_repo_beside_the_checkout_means_nothing_is_cut(tmp_path):
    _lake, checkout, tree = _with_sibling_source(tmp_path, sibling=False)

    def never(argv, **kwargs):
        raise AssertionError("cut a sibling from nothing")

    assert wt_env.link_path_sources(tree, checkout, runner=never) == []


def test_a_refused_cut_is_named_and_never_raised(tmp_path):
    _lake, checkout, tree = _with_sibling_source(tmp_path)

    def refused(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 128, "", "fatal: 'x' is a missing but locked worktree"
        )

    [line] = wt_env.link_path_sources(tree, checkout, runner=refused)
    assert "could not cut" in line and "locked worktree" in line

    def gone(argv, **kwargs):
        raise FileNotFoundError("git")

    [line] = wt_env.link_path_sources(tree, checkout, runner=gone)
    assert "could not cut" in line


# --- a tree cut `--no-checkout`: what `claude --worktree` does ------------------
# git skips `post-checkout` for a no-checkout add, so every Claude worktree started with
# no `.venv`. The `git reset --hard` that fills the tree fires `post-index-change 1 0`.


def test_a_working_tree_update_in_a_tree_with_no_venv_is_this_hooks_business(tmp_path):
    assert wt_env.is_unprovisioned_tree_update(["1", "0"], tmp_path) is True
    assert wt_env.is_unprovisioned_tree_update(["0", "0"], tmp_path) is False, "a `git add`"
    assert wt_env.is_unprovisioned_tree_update([], tmp_path) is False
    (tmp_path / ".venv").mkdir()
    assert wt_env.is_unprovisioned_tree_update(["1", "0"], tmp_path) is True, (
        "a bare .venv is what a failed sync leaves"
    )
    wt_env.mark_provisioned(tmp_path, True)
    assert wt_env.is_unprovisioned_tree_update(["1", "0"], tmp_path) is False, (
        "a provisioned tree pays one stat and nothing else"
    )


def test_a_no_checkout_worktree_filled_by_a_reset_is_provisioned(tmp_path, monkeypatch, capsys):
    """End to end against the real sequence, with the hook installed as the dispatcher
    in `scripts/git-hooks/` would be, so what is asserted is that git calls it at all."""
    checkout = _repo(tmp_path / "carameli")
    (checkout / "uv.lock").write_text("", encoding="utf-8")
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-qm", "lock")
    (checkout / ".venv").mkdir()
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    fired = hooks / "fired.txt"
    (hooks / "post-index-change").write_text(
        f'#!/bin/sh\necho "$1 $(pwd)" >> "{fired.as_posix()}"\n', encoding="utf-8"
    )
    (hooks / "post-index-change").chmod(0o755)
    (hooks / "post-checkout").write_text(
        f'#!/bin/sh\necho "post-checkout" >> "{fired.as_posix()}"\n', encoding="utf-8"
    )
    (hooks / "post-checkout").chmod(0o755)
    tree = tmp_path / ".worktrees" / "wt"
    hooked = ("-c", f"core.hooksPath={hooks.as_posix()}")
    subprocess.run(
        ["git", "-C", str(checkout), *hooked, "worktree", "add", "--no-checkout", "-q", str(tree)],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(tree), *hooked, "reset", "--hard", "-q"], check=True)
    lines = fired.read_text(encoding="utf-8").splitlines()
    assert "post-checkout" not in lines, "git skips it for a no-checkout add: the gap itself"
    assert [line.split(" ", 1)[0] for line in lines] == ["1"]

    monkeypatch.setattr(wt_env.shutil, "which", lambda name: "uv")
    run = _Run()
    assert wt_env.index_change_main(["1", "0"], root=tree, runner=run, environ={}) == 0
    assert ".venv provisioned" in capsys.readouterr().out
    assert [argv[:2] for argv, _ in run.calls] == [["uv", "sync"]]


def test_a_rebase_in_a_claude_session_tree_provisions_nothing(tmp_path, monkeypatch, capsys):
    """d39af68f: Claude Code's own git runs with hooks off, so `post-index-change 1` in a
    `.claude/worktrees` tree is a session's later rebase or reset, and that tree stays
    bare: no `uv sync`, no seeded `.env`."""
    checkout = _repo(tmp_path / "d2-trader")
    (checkout / ".venv").mkdir()
    (checkout / ".env").write_text("SECRET=1\n", encoding="utf-8")
    tree = _worktree(checkout, checkout / ".claude" / "worktrees" / "goofy")
    (tree / "uv.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(wt_env.shutil, "which", lambda name: "uv")
    run = _Run()
    assert wt_env.claude_session_tree(tree) is True
    assert wt_env.index_change_main(["1", "0"], root=tree, runner=run, environ={}) == 0
    assert run.calls == []
    assert capsys.readouterr().out == ""
    assert not (tree / ".env").exists()
    assert wt_env.claude_session_tree(tmp_path / ".worktrees" / "goofy") is False
    assert wt_env.claude_session_tree(checkout / ".claude" / "worktrees") is False


def test_the_index_change_hook_leaves_a_provisioned_tree_and_the_checkout_alone(tmp_path):
    checkout = _repo(tmp_path / "carameli", compose=False)
    (checkout / "uv.lock").write_text("", encoding="utf-8")
    (checkout / ".venv").mkdir()
    run = _Run()
    assert wt_env.index_change_main(["1", "0"], root=checkout, runner=run, environ={}) == 0
    tree = _worktree(checkout, tmp_path / "wt")
    (tree / ".venv").mkdir()
    wt_env.mark_provisioned(tree, True)
    assert wt_env.index_change_main(["1", "0"], root=tree, runner=run, environ={}) == 0
    assert wt_env.index_change_main(["0", "0"], root=tmp_path / "nowhere") == 0
    assert run.calls == []


@pytest.mark.parametrize("mark", wt_env.NODE_INSTALL_MARKS)
def test_node_modules_is_installed_only_once_a_package_manager_says_so(tmp_path, mark):
    """fcf111b9: an empty `node_modules`, behind a link, read as an install and `vite`
    was missing. Each package manager's own end-of-install file is the evidence."""
    node_modules = tmp_path / "node_modules"
    assert wt_env.node_modules_installed(node_modules) is False
    (node_modules / ".vite").mkdir(parents=True)
    assert wt_env.node_modules_installed(node_modules) is False, "a cache is not an install"
    (node_modules / mark).write_text("", encoding="utf-8")
    assert wt_env.node_modules_installed(node_modules) is True
