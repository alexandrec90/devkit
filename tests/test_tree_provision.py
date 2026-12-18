"""`scripts/tree_provision.py`: a worktree is provisioned before a session opens in it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_tabs
import tree_provision


def test_provisioning_runs_the_one_verb_with_yes_and_reports_a_failure(tmp_path, capsys):
    """Without `--yes` the verb only prints its plan -- the first session to follow the
    rule's "run the provisioning command" was left with no `.venv` that way."""
    seen = []

    def runner(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, len(seen) - 1, "", "uv: lockfile out of date")

    assert tree_provision.provision(tmp_path, runner) is True
    assert seen[0][1:] == [str(tree_provision.WORKTREE), "provision", str(tmp_path), "--yes"]
    assert tree_provision.WORKTREE.is_file()
    assert tree_provision.provision(tmp_path, runner) is False
    assert "lockfile out of date" in capsys.readouterr().err
    assert tree_provision.argv(tmp_path)[-1] == "--yes"


def test_what_runs_is_said_before_it_starts(tmp_path, capsys):
    """1be306c4: the output is captured, so a cold `uv sync` was minutes of silence and
    a slow provision read like a hung one."""
    seen = []

    def runner(argv, **_kwargs):
        seen.append(capsys.readouterr().out)
        return subprocess.CompletedProcess(argv, 0, "", "")

    tree_provision.provision(tmp_path, runner)
    assert f"provisioning {tmp_path}" in seen[0]
    assert "provision" in seen[0] and "--yes" in seen[0]


def test_the_childs_output_is_read_as_utf8_and_a_failure_is_left_as_the_trees_friction(
    tmp_path,
):
    """cp1252 could not decode a byte of `uv`'s output: the reader thread's traceback
    landed in the pass's output and the watchdog sent a rescue at a pass that had
    finished. And a failure only printed reached no ledger; the tree's friction file is
    what the next pass files."""
    kwargs = {}

    def runner(argv, **given):
        kwargs.update(given)
        return subprocess.CompletedProcess(argv, 1, "", "npm ci (frontend) could not run")

    assert tree_provision.provision(tmp_path, runner) is False
    assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
    friction = (tmp_path / "logs" / "friction.md").read_text(encoding="utf-8")
    assert friction.startswith("- provisioning this tree failed before the session opened: ")
    assert "npm ci (frontend) could not run" in friction
    assert tree_provision.provision(tmp_path, runner) is False
    assert (tmp_path / "logs" / "friction.md").read_text(encoding="utf-8").count("- ") == 2


def test_a_tree_whose_own_dependencies_do_not_resolve_is_not_the_harness_s_friction(tmp_path):
    """e155cd23: `worktree.py provision` said only npm's last line, and the friction line
    it left went on the devkit ledger though carameli's own manifest was the cause and
    the PR's gate failed on it too. The step now says the ERESOLVE line, which keeps it
    off the friction file."""

    def runner(argv, **_given):
        said = "FAILED provision: .devkit.toml install_command failed: npm error code ERESOLVE"
        return subprocess.CompletedProcess(argv, 1, said, "")

    assert tree_provision.provision(tmp_path, runner) is False
    assert not (tmp_path / "logs" / "friction.md").exists()


def test_provisioning_ends_by_the_passs_deadline(monkeypatch, tmp_path):
    """565bf960: on 2026-12-18 the pass's send step ran `worktree.py provision` through
    `run_windowless`, which no `sweep.until` reaches, while a stalled `uv sync` sat out
    its own 600 s; the watchdog stopped the pass at 25 minutes and the session it was
    opening never started (a545333b). The default runner is now `run_bounded`, held to
    its own ceiling and to the caller's deadline."""
    seen = []

    def bounded(argv, timeout, **kwargs):
        seen.append((argv, timeout, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tree_provision.sweep, "run_bounded", bounded)
    assert tree_provision.provision(tmp_path) is True
    argv, timeout, kwargs = seen[0]
    assert argv == tree_provision.argv(tmp_path)
    assert timeout == tree_provision.PROVISION_BOUND
    assert "capture_output" not in kwargs and "check" not in kwargs

    # A real child, past an already-spent deadline, is not started at all.
    monkeypatch.undo()
    with tree_provision.sweep.until(0.0):
        assert tree_provision.provision(tmp_path) is False
    assert not (tmp_path / "logs" / "friction.md").exists()  # the pass's clock, not the tree


def test_a_provision_the_ceiling_ended_is_the_trees_friction(tmp_path):
    """A timed-out provision with time left on the pass is the tree's problem, said."""

    def bounded(argv, **_kwargs):
        said = "timed out after 1200s; ended it and its children"
        return subprocess.CompletedProcess(argv, tree_provision.sweep.TIMED_OUT, "", said)

    assert tree_provision.provision(tmp_path, bounded) is False
    friction = (tmp_path / "logs" / "friction.md").read_text(encoding="utf-8")
    assert "timed out after 1200s" in friction


def test_a_background_session_is_opened_only_in_a_provisioned_tree(monkeypatch, tmp_path):
    """`agent_tabs.launch_background` is the one place the pass opens a session, so it
    provisions first, before the session's own spawn -- through the bounded runner, not
    the launch's unbounded one, so the pass's deadline reaches it (565bf960)."""
    spawned = []

    def runner(argv, **_kwargs):
        spawned.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tree_provision.sweep, "run_bounded", runner)
    monkeypatch.setattr(agent_tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(agent_tabs, "is_elevated", lambda: False)
    launch = agent_tabs.agent_models.Launch("claude-bg")
    assert agent_tabs.launch_background(launch, tmp_path, "fix it", False, runner) == 0
    assert spawned[0] == tree_provision.argv(tmp_path) and spawned[1][-1] == "fix it"


def test_the_hooks_venv_mark_does_not_vouch_for_node_modules(tmp_path):
    """A roguelike tree carried the hook's mark and no `node_modules`, and vitest could not
    run in it: the mark proves the `.venv`, and the frontend tier is checked on its own."""
    assert tree_provision.needs_provision(tmp_path) is True  # no mark: nothing installed
    mark = tmp_path / tree_provision.worktree_env.PROVISIONED
    mark.parent.mkdir(parents=True)
    mark.write_text("", encoding="utf-8")
    assert tree_provision.needs_provision(tmp_path) is False  # no frontend tier to install

    manifest = tmp_path / ".devkit.toml"
    manifest.write_text('[frontend]\nenabled = true\ndir = "web"\n', encoding="utf-8")
    assert tree_provision.needs_provision(tmp_path) is True
    (tmp_path / "web" / "node_modules").mkdir(parents=True)
    (tmp_path / "web" / "node_modules" / ".package-lock.json").write_text("{}", encoding="utf-8")
    assert tree_provision.needs_provision(tmp_path) is False


def test_an_empty_node_modules_is_not_an_install(tmp_path):
    """fcf111b9: a `claude --worktree` tree's `node_modules` linked to its checkout's,
    which existed and was empty, so `npm run dev` found no `vite`. The check used to be
    `is_dir`, which passed it."""
    (tmp_path / ".devkit.toml").write_text(
        '[frontend]\nenabled = true\ndir = "."\n', encoding="utf-8"
    )
    (tmp_path / "node_modules").mkdir()
    assert tree_provision.frontend_missing(tmp_path) is True
    (tmp_path / "node_modules" / ".package-lock.json").write_text("{}", encoding="utf-8")
    assert tree_provision.frontend_missing(tmp_path) is False
