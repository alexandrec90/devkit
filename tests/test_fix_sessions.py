"""`scripts/fix_sessions.py`: a mode becomes a tab or a background session, never a shell."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_sessions


def test_the_background_argv_passes_the_prompt_as_one_argument():
    """No shell in this mode, so no quoting -- and the words handed over are the same
    ones the tab mode hands over."""
    assert fix_sessions.background_argv("claude", "do a; b") == ["claude", "--bg", "do a; b"]


def test_the_three_modes_map_to_two_clis_and_two_ways_of_opening():
    """Codex has no background session, so there is deliberately no `codex-bg`."""
    assert fix_sessions.AGENT_MODES["claude"] == ("claude", fix_sessions.TAB)
    assert fix_sessions.AGENT_MODES["claude-bg"] == ("claude", fix_sessions.BACKGROUND)
    assert fix_sessions.AGENT_MODES["codex"] == ("codex", fix_sessions.TAB)
    assert "codex-bg" not in fix_sessions.AGENT_MODES


def test_the_background_launch_runs_the_resolved_exe_in_the_box(monkeypatch, tmp_path):
    seen = {}

    def runner(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, "session abc123", "")

    # `which` resolves to an absolute path, and that resolved path is what must be
    # spawned: the argv is handed to `subprocess.run` with no shell, so the bare name
    # would be looked up a second time -- against the child's PATH, not this one's.
    resolved = r"C:\bin\claude.exe"
    monkeypatch.setattr(fix_sessions.shutil, "which", lambda _cli: resolved)
    code = fix_sessions.launch_background("claude", tmp_path, "fix #412", False, runner)
    assert code == fix_sessions.EXIT_OK
    assert seen["argv"] == [resolved, "--bg", "fix #412"]
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    switch = fix_sessions.agent_box.harness_switch
    assert switch.HOOKS_OFF_ENV not in seen["kwargs"]["env"]


def test_the_background_launch_carries_the_hooks_switch_as_an_env_var(monkeypatch, tmp_path):
    """There is no shell in this mode, so the `$env:` prefix the tab uses has nowhere to
    go -- the switch has to reach the child through its environment or not at all."""
    seen = {}

    def runner(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(fix_sessions.shutil, "which", lambda _cli: "claude")
    fix_sessions.launch_background("claude", tmp_path, "p", True, runner)
    switch = fix_sessions.agent_box.harness_switch
    assert seen["env"][switch.HOOKS_OFF_ENV] == switch.HOOKS_OFF_VALUE


def test_a_cli_that_is_not_on_path_is_reported_rather_than_spawned(monkeypatch, tmp_path, capsys):
    def explode(*_a, **_k):
        raise AssertionError("nothing should be spawned")

    monkeypatch.setattr(fix_sessions.shutil, "which", lambda _cli: None)
    code = fix_sessions.launch_background("claude", tmp_path, "p", False, explode)
    assert code == fix_sessions.EXIT_FAILED
    assert "not on PATH" in capsys.readouterr().out


def test_a_background_session_that_failed_to_start_is_a_failure(monkeypatch, tmp_path):
    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "no credit")

    monkeypatch.setattr(fix_sessions.shutil, "which", lambda _cli: "claude")
    code = fix_sessions.launch_background("claude", tmp_path, "p", False, runner)
    assert code == fix_sessions.EXIT_FAILED


def test_open_session_is_the_one_place_a_mode_becomes_a_tab_or_a_background(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(
        fix_sessions.agent_box,
        "open_agent",
        lambda cli, tree, branch, run, **k: opened.append(("tab", cli, k["title"])) or 0,
    )
    monkeypatch.setattr(
        fix_sessions,
        "launch_background",
        lambda cli, tree, prompt, off, run: opened.append(("bg", cli, prompt)) or 0,
    )
    fix_sessions.open_session("codex", tmp_path, "agent/x", "p", "t")
    fix_sessions.open_session("claude-bg", tmp_path, "agent/x", "p", "t")
    assert opened == [("tab", "codex", "t"), ("bg", "claude", "p")]
