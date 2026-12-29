"""`scripts/agent_tabs.py`: what a paid session's terminal tab is made of.

These tests moved here with the code, out of `tests/test_agent_box.py`, when the tab tier
was split off `agent-box.py` -- see that module's docstring for why. They are the same
assertions: the window a tab joins, the semicolon escaping that stopped one click opening
two tabs, the profile lookup, and the two lines the operator reads as it opens.

Everything that acts takes a runner and is driven with a fake one; the argv builders are
pure and are driven directly.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from support import load_script

tabs = load_script("scripts/agent_tabs.py")
agent_models = load_script("scripts/agent_models.py")

CLAUDE = agent_models.Launch("claude")
CODEX = agent_models.Launch("codex")


@pytest.fixture(autouse=True)
def _not_elevated(monkeypatch):
    """A fixer runs these elevated on some machines; the launch under test is not."""
    monkeypatch.setattr(tabs, "is_elevated", lambda: False)


class FakeRunner:
    """A `subprocess.run` stand-in that records argv and always succeeds."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kwargs):
        self.calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0, "", "")


def _never(*_args, **_kwargs):
    raise AssertionError("nothing should have been spawned")


# --- the terminal ---------------------------------------------------------------------


def test_the_agent_tab_attaches_to_the_window_the_operator_is_looking_at():
    """`-w 0` is "most recently used window, create one only if there is none", which is
    the ask: a box belongs where the operator already is. `resume-sessions.py` forced
    `-w -1` until 2026-09-14 and now defaults to this too."""
    argv = tabs.wt_argv("agent/thing-0903", Path("C:/boxes/x"), "claude")
    assert argv[:3] == ["-w", "0", "new-tab"]
    assert "-NoExit" in argv
    assert argv[-1] == "claude"
    assert argv[argv.index("-d") + 1] == str(Path("C:/boxes/x"))


def test_the_kill_switchs_semicolon_does_not_open_a_second_tab():
    """The regression this file exists for: `wt` re-parses its own command line, so the
    `;` `agent_command` writes between the assignment and the agent used to end the tab's
    command there and start a second sub-command out of the rest -- two tabs per PR, the
    second one answering "The system cannot find the file specified" because it tried to
    launch `claude '<prompt>'` as an executable."""
    command = tabs.agent_command(CLAUDE, True, "fix it")
    argv = tabs.wt_argv("agent/thing-0903", Path("C:/boxes/x"), command)
    embedded = argv[argv.index("-Command") + 1]
    assert ";" in command
    assert embedded == command.replace(";", "\\;")
    assert ";" not in embedded.replace("\\;", "")


def test_a_command_with_no_semicolon_reaches_the_tab_untouched():
    """The ordinary case -- `spawn` with the harness running -- must not grow a backslash."""
    assert tabs.wt_argv("b", Path("C:/boxes/x"), "claude")[-1] == "claude"


def test_a_tab_opens_under_the_agent_profile_when_the_machine_has_one():
    """The `+` button beside an agent tab used to answer with the default profile in the
    default directory, and Duplicate Tab replayed a bare shell, because a tab built from
    an overridden command line has no profile of its own. `-p` is what gives it one."""
    argv = tabs.wt_argv("agent/thing-0903", Path("C:/boxes/x"), "claude", profile="Agent")
    assert argv[:5] == ["-w", "0", "new-tab", "-p", "Agent"]
    assert argv[argv.index("-d") + 1] == str(Path("C:/boxes/x"))


def test_a_machine_that_never_registered_the_profile_opens_the_tab_it_always_did():
    """The installer is a machine-level step; a checkout that has not run it must still
    open sessions, so no `-p` rather than one naming a profile that is not there."""
    assert "-p" not in tabs.wt_argv("b", Path("C:/boxes/x"), "claude")


def test_the_profile_is_read_from_the_machine_rather_than_guessed(monkeypatch, tmp_path):
    """`open_agent` is where the lookup happens, so a spawn on a machine that registered
    the profile picks it up with nothing passed down the call chain.

    Both machine lookups are stubbed, not just the profile one: `open_agent` returns
    before it spawns anything when `wt` is not on PATH, so a test that stubbed only the
    profile asserted against an empty call list on every non-Windows runner -- green
    here, red in CI, which is exactly the split the rehearsal exists to stop.
    """
    monkeypatch.setattr(tabs.shutil, "which", lambda name: "C:/wt.exe" if "wt" in name else None)
    monkeypatch.setattr(tabs.harness_switch, "hooks_are_off", lambda *_a: False)
    monkeypatch.setattr(tabs.wt_profile, "launch_name", lambda: "Agent")
    runner = FakeRunner()
    assert tabs.open_agent(CLAUDE, tmp_path, "agent/thing-0903", runner=runner) == 0
    assert runner.calls[0][runner.calls[0].index("-p") + 1] == "Agent"


def test_a_tab_that_cannot_join_the_operators_window_says_why_as_it_opens(monkeypatch, capsys):
    """The elevation mismatch, reported in the one place it reads as a cause.

    `wt_profile.py` owns what the mismatch is; what this pins is that `open_agent` prints
    it. Without it a spawn on a machine whose windows are elevated opens a window of its
    own and says only "opening claude in ..." -- which is how the same defect got
    reported twice as "the task ignores the terminal I have open".
    """
    monkeypatch.setattr(tabs.shutil, "which", lambda name: "C:/wt.exe" if "wt" in name else None)
    monkeypatch.setattr(tabs.harness_switch, "hooks_are_off", lambda *_a: False)
    monkeypatch.setattr(tabs.wt_profile, "launch_name", lambda: "Agent")
    monkeypatch.setattr(tabs.wt_profile, "launch_note", lambda: tabs.wt_profile.ELEVATION_NOTE)
    assert tabs.open_agent(CLAUDE, Path("C:/boxes/x"), "agent/x", runner=FakeRunner()) == 0
    out = capsys.readouterr().out
    assert "opening claude" in out and "elevate" in out


def test_nothing_is_said_about_windows_when_the_tab_will_land_in_one(monkeypatch, capsys):
    """The other half, and the one that decides whether the note is bearable: on a
    machine with no mismatch every spawn prints the line it always did."""
    monkeypatch.setattr(tabs.shutil, "which", lambda name: "C:/wt.exe" if "wt" in name else None)
    monkeypatch.setattr(tabs.harness_switch, "hooks_are_off", lambda *_a: False)
    monkeypatch.setattr(tabs.wt_profile, "launch_name", lambda: "Agent")
    monkeypatch.setattr(tabs.wt_profile, "launch_note", lambda: "")
    assert tabs.open_agent(CLAUDE, Path("C:/boxes/x"), "agent/x", runner=FakeRunner()) == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 1 and printed[0].startswith("opening claude in ")


def test_a_semicolon_in_the_title_or_the_directory_is_escaped_too():
    """Both are legal in a Windows path and in a git branch name, and both are strings
    this module is handed rather than writes."""
    argv = tabs.wt_argv("agent/odd;name", Path("C:/box;es/x"), "claude")
    assert argv[argv.index("--title") + 1] == "agent/odd\\;name"
    assert ";" not in argv[argv.index("-d") + 1].replace("\\;", "")


def test_the_kill_switch_is_exported_into_the_tab_when_it_is_on():
    """Claude reads `env` out of the user settings file. Codex reads no settings file of
    ours, so without this a Codex session in a box would run hooks the operator had
    switched off everywhere else."""
    assert tabs.agent_command(CODEX, True).startswith("$env:DEVKIT_HOOKS_OFF='1'; ")
    assert tabs.agent_command(CODEX, True).endswith("codex")


def test_nothing_is_exported_when_the_harness_is_running():
    assert tabs.agent_command(CLAUDE, False).startswith("claude ")
    assert tabs.agent_command(CODEX, False) == "codex"


def test_a_claude_tab_is_told_at_system_level_to_write_files_with_the_tools():
    """8c344a25: a person's session patched a test through `python - <<'EOF'`. A tab
    runs the same bypass-mode system prompt a background session does, so it gets the
    same rule at the same level -- Codex has no such flag and is handed nothing."""
    rule = f"'--append-system-prompt' {tabs.ps_quote(tabs.FILE_WRITES)}"
    assert tabs.agent_command(CLAUDE, False) == f"claude {rule}"
    assert ";" not in tabs.FILE_WRITES, "wt would split the tab's command line on it"


def test_asking_for_no_agent_opens_no_terminal(capsys):
    assert (
        tabs.open_agent(agent_models.Launch("none"), Path("C:/boxes/x"), "agent/x", runner=_never)
        == tabs.EXIT_OK
    )
    assert "no agent requested" in capsys.readouterr().out


def test_a_machine_without_windows_terminal_is_told_what_to_type(monkeypatch, capsys):
    monkeypatch.setattr(tabs.shutil, "which", lambda _name: None)
    monkeypatch.setattr(tabs.harness_switch, "hooks_are_off", lambda *_a: False)
    assert tabs.open_agent(CLAUDE, Path("C:/boxes/x"), "agent/x", runner=_never) == tabs.EXIT_OK
    assert "run this yourself" in capsys.readouterr().out


# --- what the agent is told ---------------------------------------------------------


def test_a_prompt_reaches_powershell_as_a_single_quoted_literal():
    """Single quotes because PowerShell expands `$` and backticks inside double ones."""
    command = tabs.agent_command(CLAUDE, False, "fix $env:PATH and `x`")
    assert command.endswith(" 'fix $env:PATH and `x`'")


def test_an_apostrophe_in_a_prompt_is_doubled_not_escaped():
    assert tabs.ps_quote("it's") == "'it''s'"


def test_a_session_with_no_prompt_is_unchanged():
    """`spawn` and `attach` hand over a box with no topic, and must keep doing so."""
    assert tabs.agent_command(CODEX, False) == "codex"


def test_the_hooks_off_prefix_survives_a_prompt(monkeypatch):
    command = tabs.agent_command(CLAUDE, True, "do the thing")
    assert command.startswith("$env:")
    assert "; claude '" in command and command.endswith(" 'do the thing'")


# --- the other way a session opens ---------------------------------------------------


def test_the_background_argv_passes_the_prompt_as_one_argument():
    """No shell in this mode, so no quoting -- and the words handed over are the same
    ones the tab mode hands over."""
    argv = tabs.background_argv("claude", CLAUDE, "do a; b")
    assert argv[-1] == "do a; b" and argv.count("do a; b") == 1


def test_a_background_session_is_told_at_system_level_to_write_files_with_the_tools():
    """Bypass-permissions mode's own system prompt tells a session to prefer heredocs and
    `sed` for file changes, and it outranked the user-turn prompt's ban: five fixers in
    two supervised rounds wrote through a heredoc anyway. The rule rides at that level,
    before the variadic `--disallowedTools` so that flag cannot swallow it."""
    argv = tabs.background_argv("claude", CLAUDE, "fix it")
    at = argv.index("--append-system-prompt")
    assert argv[at + 1] == tabs.FILE_WRITES
    assert "Write and Edit" in tabs.FILE_WRITES and "heredoc" in tabs.FILE_WRITES
    # 2fda8900: the ban, "overriding any other guidance", left a .env edit only a Read
    # of its secrets or a regex; the rule names the helper that needs neither.
    assert "scripts/hooks/env-keys.py" in tabs.FILE_WRITES
    assert at < argv.index("--disallowedTools")


def test_every_background_launcher_in_scripts_appends_the_file_writes_rule():
    """9347fab3: the fleet audit, since retired, built its own `claude --bg` argv without the rule, and
    its session patched a script through a heredoc. Any script that spells `"--bg"`
    spells `"--append-system-prompt"` too, so a new launcher cannot drop it again."""
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    missing = [
        path.name
        for path in sorted(scripts.glob("*.py"))
        if '"--bg"' in (text := path.read_text(encoding="utf-8"))
        and '"--append-system-prompt"' not in text
    ]
    assert missing == []


def _launched_rules(monkeypatch, tree: Path) -> str:
    """The `--append-system-prompt` value a background launch into `tree` carries."""
    seen = {}

    def runner(argv, **_kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: None)
    assert tabs.launch_background(CLAUDE, tree, "p", False, runner) == tabs.EXIT_OK
    return seen["argv"][seen["argv"].index("--append-system-prompt") + 1]


def test_a_session_sent_into_a_box_is_told_it_is_already_isolated(monkeypatch, tmp_path):
    """373f5527: a background session's own system prompt says to call EnterWorktree
    unless its cwd is under `.claude/worktrees/`, and a box is not -- so an upgrade fixer
    in `.worktrees/` called it and was refused: "is the current working directory". The
    answer rides at the level of the instruction it answers, like `FILE_WRITES`."""
    box = tmp_path / ".worktrees" / "carameli--devkit-upgrade-v0-11-80-1104"
    box.mkdir(parents=True)
    rules = _launched_rules(monkeypatch, box)
    assert rules.startswith(tabs.FILE_WRITES)
    assert tabs.IN_A_BOX in rules and "EnterWorktree" in tabs.IN_A_BOX


def test_a_session_tree_needs_no_word_on_isolation(monkeypatch, tmp_path):
    """Under `.claude/worktrees/` the CLI's own clause already excuses it, and a line
    every fixer pays for must not be spent saying what the prompt says."""
    tree = tmp_path / "devkit" / ".claude" / "worktrees" / "fix-harness-ledger-1104"
    tree.mkdir(parents=True)
    rules = _launched_rules(monkeypatch, tree)
    assert rules.startswith(tabs.FILE_WRITES)
    assert "isolate" not in rules


def test_a_tree_that_is_no_box_is_never_told_it_is_isolated():
    """The claim is true of a box and of nothing else: a static checkout told this would
    edit its default branch in place."""
    assert "isolate" not in tabs.system_rules(Path("C:/ws/carameli"))


def test_every_background_session_is_handed_a_load_that_starves_nothing(monkeypatch, tmp_path):
    """ebcc124f: a robo QA session wrote its own CPU burner, which outranked every
    scheduled job for eight minutes. The tool that does it safely is named by a path that
    exists, since the session may be any project's."""
    rules = _launched_rules(monkeypatch, tmp_path)
    assert tabs.load_rule() in rules
    named = tabs.load_rule().split('"')[3]
    assert Path(named).is_absolute() and Path(named).name == "under-load.py"
    assert Path(named).is_file()


def test_a_launch_the_deadline_overtook_is_not_made_nor_left_stamped(monkeypatch, tmp_path):
    """84dad81f: provisioning ran the pass out of time. A launch refused there would be
    recorded, and the next pass would file a session that never started."""
    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: False)
    monkeypatch.setattr(tabs.sweep, "past_until", lambda: True)
    tabs.fix_reports.stamp(tmp_path, "k", "w")

    def runner(*_a, **_k):
        pytest.fail("launched past the deadline")

    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, runner) == tabs.EXIT_FAILED
    assert tabs.fix_reports.read_stamp(tmp_path) == {}
    assert not (tmp_path / tabs.fix_reports.LAUNCH_FILE).exists()
    tabs.fix_reports.unstamp(tmp_path)  # a tree with no stamp is left as it is


def test_a_background_session_may_not_ask_and_the_flag_cannot_swallow_the_prompt():
    """Nobody watches it: a fixer that asked sat there. `--disallowedTools` is variadic
    and takes every argument after it -- ordering alone did not stop it: placed before
    `--bg` it swallowed the prompt, and the job's `respawnFlags` showed the prompt as a
    tool name. Only `--` ends it, and the prompt must be the one argument after that."""
    argv = tabs.background_argv("claude", CLAUDE, "fix it")
    at = argv.index("--disallowedTools")
    assert argv[at + 1] == "AskUserQuestion"
    assert argv[-2:] == ["--", "fix it"] and argv.count("--") == 1
    assert argv.index("--bg") < at


def test_a_background_session_loads_no_mcp_server():
    """Each fixer started the user's MCP servers -- chrome-devtools-mcp was three node
    processes, ~260 MB, in a ~700 MB session -- and nine concurrent fixers ran the
    machine out of memory. A fixer uses `gh` and the file tools; it drives no browser."""
    argv = tabs.background_argv("claude", CLAUDE, "fix it")
    assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
    assert argv.index("--strict-mcp-config") < argv.index("--")


def test_the_background_launch_runs_the_resolved_exe_in_the_box(monkeypatch, tmp_path):
    seen = {}

    def runner(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, "session abc123", "")

    # `which` resolves to an absolute path, and that resolved path is what must be
    # spawned: the argv is handed to `subprocess.run` with no shell, so the bare name
    # would be looked up a second time -- against the child's PATH, not this one's.
    resolved = r"C:\bin\claude.exe"
    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: resolved)
    code = tabs.launch_background(CLAUDE, tmp_path, "fix #412", False, runner)
    assert code == tabs.EXIT_OK
    assert seen["argv"][:2] == [resolved, "--bg"] and seen["argv"][-2:] == ["--", "fix #412"]
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    assert tabs.harness_switch.HOOKS_OFF_ENV not in seen["kwargs"]["env"]


def test_a_background_session_is_named_for_the_tree_it_was_sent_into(monkeypatch, tmp_path):
    """f1826e43: `claude agents` titled every fixer from the same opening sentence, and a
    sweep messaged two sessions to reach one. The name is the tree, with its checkout."""
    tree = tmp_path / "devkit" / ".claude" / "worktrees" / "fix-harness-ledger-0927-17"
    tree.mkdir(parents=True)
    seen = {}

    def runner(argv, **_kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: None)
    tabs.launch_background(CLAUDE, tree, "p", False, runner)
    argv = seen["argv"]
    assert argv[argv.index("--name") + 1] == "devkit/fix-harness-ledger-0927-17"
    assert argv.index("--name") < argv.index("--disallowedTools")


def test_a_tree_outside_a_session_tier_is_named_by_itself(tmp_path):
    assert tabs.session_name(tmp_path / ".worktrees" / "carameli--task-0824") == (
        "carameli--task-0824"
    )
    assert "--name" not in tabs.background_argv("claude", CLAUDE, "p")


def test_the_background_launch_carries_the_hooks_switch_as_an_env_var(monkeypatch, tmp_path):
    """There is no shell in this mode, so the `$env:` prefix the tab uses has nowhere to
    go -- the switch has to reach the child through its environment or not at all."""
    seen = {}

    def runner(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    tabs.launch_background(CLAUDE, tmp_path, "p", True, runner)
    switch = tabs.harness_switch
    assert seen["env"][switch.HOOKS_OFF_ENV] == switch.HOOKS_OFF_VALUE


def test_a_cli_that_is_not_on_path_is_reported_rather_than_spawned(monkeypatch, tmp_path, capsys):
    def explode(*_a, **_k):
        raise AssertionError("nothing should be spawned")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: None)
    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, explode) == tabs.EXIT_FAILED
    assert "not on PATH" in capsys.readouterr().out


def test_a_background_session_that_failed_to_start_is_a_failure(monkeypatch, tmp_path):
    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "no credit")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, runner) == tabs.EXIT_FAILED


def _launch_seen(monkeypatch, tree, prompt):
    seen = {}

    def runner(argv, **_kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: None)
    assert tabs.launch_background(CLAUDE, tree, prompt, False, runner) == tabs.EXIT_OK
    return seen["argv"]


def test_a_prompt_too_long_for_a_command_line_is_handed_over_as_a_file(monkeypatch, tmp_path):
    """30a39729: devkit's robo QA brief quoted every merged PR, and `CreateProcess`
    refused the launch with `[WinError 206] The filename or extension is too long`. The
    whole prompt goes into the tree, and the argument keeps its opening and says where."""
    opening = "You are a robo QA session.\n"
    prompt = opening + "PR body line\n" * 5_000
    argv = _launch_seen(monkeypatch, tmp_path, prompt)
    assert len(subprocess.list2cmdline(argv)) <= tabs.COMMAND_LINE_LIMIT
    assert argv[-1].startswith(opening) and tabs.PROMPT_FILE.as_posix() in argv[-1]
    assert (tmp_path / tabs.PROMPT_FILE).read_text(encoding="utf-8") == prompt


def test_fitted_prompt_cuts_its_opening_at_a_line_end(tmp_path):
    """The kept opening ends on a whole line, so no sentence is handed over half-said."""
    prompt = "first line\n" + "x" * (tabs.COMMAND_LINE_LIMIT + 10)
    fitted = tabs.fitted_prompt(tmp_path, ["claude", "--bg", "--", prompt])
    assert fitted[:3] == ["claude", "--bg", "--"]
    assert fitted[-1].startswith("first line\n\n[This prompt is too long")


def test_a_prompt_that_fits_is_passed_whole_and_writes_no_file(monkeypatch, tmp_path):
    argv = _launch_seen(monkeypatch, tmp_path, "fix #412")
    assert argv[-1] == "fix #412"
    assert not (tmp_path / tabs.PROMPT_FILE).exists()


def test_a_launch_the_os_refuses_is_a_recorded_failure_not_an_exception(monkeypatch, tmp_path):
    """30a39729: the `OSError` escaped `robo_qa.open_session`, so the tree it cut was left
    behind with no launch record, and the dispatch read back as "never started" with
    nothing to say why. Refused, it is the same failure as a launcher exiting 1."""

    def runner(_argv, **_kwargs):
        raise OSError(206, "The filename or extension is too long")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: None)
    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, runner) == tabs.EXIT_FAILED
    assert tabs.fix_reports.launch_refused(tmp_path)
    assert "too long" in tabs.fix_reports.launch_line(tmp_path)


UNREACHABLE = (
    "Starting background service…\nCouldn't reach the background service (background "
    "service did not become reachable within 45s) — run 'claude daemon status'\n"
)


@pytest.mark.parametrize(
    "answers,code,calls",
    [
        ([(1, "", UNREACHABLE), (0, "session s-1 started", "")], tabs.EXIT_OK, 2),
        ([(1, "", UNREACHABLE), (1, "", UNREACHABLE)], tabs.EXIT_FAILED, 2),
        ([(1, "", "no credit"), (0, "session s-1 started", "")], tabs.EXIT_FAILED, 1),
    ],
    ids=["started-on-the-second-try", "never-up", "other-failure-not-retried"],
)
def test_a_background_service_that_was_not_up_yet_gets_one_more_launch(
    monkeypatch, tmp_path, answers, code, calls
):
    """416563f4: the pass's first launch timed out waiting for the service it was
    starting, and the session was filed dead; the re-send eight seconds later found the
    service up. Only that failure is retried -- one that may have started a session
    would start two."""
    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: True)
    queue, seen = iter(answers), []

    def runner(argv, **_kwargs):
        if argv[1:] == ["daemon", "status"]:
            return subprocess.CompletedProcess(argv, 0, "control.sock: unreachable", "")
        seen.append(argv)
        answer_code, out, err = next(queue)
        return subprocess.CompletedProcess(argv, answer_code, out, err)

    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, runner) == code
    assert len(seen) == calls


DAEMON_STATUS = (
    "pid:     3760\nuptime:  29226s\ncontrol.sock: unreachable\n"
    "holding this daemon open:\n  1 bg workers running (daemon waits for them to settle)\n"
)


def test_a_service_that_never_answered_is_diagnosed_in_the_evidence(monkeypatch, tmp_path):
    """2026-09-27: one service outlived its only fixer by eight hours and eight hourly
    launches lost to it, each recorded as nothing but "did not become reachable". The
    status names the holder -- in the record, not in `launch_line`, whose words are the
    finding's detail and must not change between recurrences."""
    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: True)
    monkeypatch.setattr(tabs.sys, "stderr", None)

    def runner(argv, **_kwargs):
        if argv[1:] == ["daemon", "status"]:
            return subprocess.CompletedProcess(argv, 0, DAEMON_STATUS, "")
        return subprocess.CompletedProcess(argv, 1, "", UNREACHABLE)

    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, runner) == tabs.EXIT_FAILED
    record = json.loads((tmp_path / tabs.fix_reports.LAUNCH_FILE).read_text(encoding="utf-8"))
    assert "pid:     3760" in record["diagnosis"]
    assert "3760" not in tabs.fix_reports.launch_line(tmp_path)


def test_a_launch_that_started_asks_the_service_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: True)
    seen = []

    def runner(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "backgrounded", "")

    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, runner) == tabs.EXIT_OK
    assert not any(argv[1:] == ["daemon", "status"] for argv in seen)
    record = json.loads((tmp_path / tabs.fix_reports.LAUNCH_FILE).read_text(encoding="utf-8"))
    assert "diagnosis" not in record


def test_a_status_that_cannot_run_is_said_so(tmp_path):
    def runner(argv, **_kwargs):
        raise OSError("gone")

    assert "could not run: gone" in tabs.daemon_status("claude", tmp_path, runner)


def test_only_a_failed_launch_that_names_the_service_reads_as_unreachable():
    assert tabs.service_unreachable(subprocess.CompletedProcess([], 1, "", UNREACHABLE))
    assert not tabs.service_unreachable(subprocess.CompletedProcess([], 0, UNREACHABLE, ""))
    assert not tabs.service_unreachable(subprocess.CompletedProcess([], 1, "", "no credit"))


def test_an_elevated_process_launches_nothing_and_says_why(monkeypatch, tmp_path):
    """416563f4, 91f95793: a service started elevated is one the scheduled pass cannot
    reach, so every launch it made failed until that service exited. Refused, nothing is
    spawned -- not even the tree's provisioning -- and the record the pass files a
    never-started session by names the elevation."""

    def explode(*_a, **_k):
        raise AssertionError("nothing should be spawned")

    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs, "is_elevated", lambda: True)
    monkeypatch.setattr(tabs.sys, "stderr", None)
    assert tabs.launch_background(CLAUDE, tmp_path, "p", False, explode) == tabs.EXIT_FAILED
    assert "elevated" in tabs.fix_reports.launch_line(tmp_path)


def test_elevation_is_a_windows_question(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(tabs.os, "name", "posix")
    assert tabs.is_elevated() is False


def test_every_background_launch_leaves_what_the_launcher_was_given_and_said(monkeypatch, tmp_path):
    """3728bf21: a session that never started left nothing but its tree, so a sweep
    grepped transcripts to learn the launcher had swallowed the prompt. The argv -- the
    prompt as its length, since it is the stamp's business -- and the launcher's own
    answer are kept in the tree, whether it exited 0 or not."""
    record = tmp_path / tabs.fix_reports.LAUNCH_FILE
    monkeypatch.setattr(tabs.shutil, "which", lambda _cli: "claude")
    monkeypatch.setattr(tabs.tree_provision, "provision", lambda *_a: True)
    answers = iter([(0, "session s-1 started", ""), (1, "", "no credit")])

    def runner(argv, **_kwargs):
        code, out, err = next(answers)
        return subprocess.CompletedProcess(argv, code, out, err)

    # c47026f9: the scheduled pass runs under `pythonw.exe`, whose `sys.stdout` is None, and
    # `sys.stdout.write` raised after the session had launched -- a crash for a success.
    monkeypatch.setattr(tabs.sys, "stdout", None)
    monkeypatch.setattr(tabs.sys, "stderr", None)
    for code in (tabs.EXIT_OK, tabs.EXIT_FAILED):
        assert tabs.launch_background(CLAUDE, tmp_path, "fix #412 now", False, runner) == code
        kept = json.loads(record.read_text(encoding="utf-8"))
        assert kept["argv"][:2] == ["claude", "--bg"] and kept["argv"][-1] == "<prompt: 12 chars>"
    assert (kept["returncode"], kept["stderr"]) == (1, "no credit")


# --- the two halves the resume task shares ------------------------------------------


def test_the_tab_clause_is_the_part_a_batch_can_repeat():
    """`resume-sessions.py` opens several tabs in one `wt` invocation and supplies its own
    `-w` once, ahead of all of them, so everything that differs per tab is `tab_argv` and
    `wt_argv` is that plus the window. Two copies of the clause is what this replaced."""
    clause = tabs.tab_argv("t", Path("C:/w"), "claude", profile="Agent")
    assert clause[0] == "new-tab" and "-w" not in clause
    assert tabs.wt_argv("t", Path("C:/w"), "claude", profile="Agent") == [
        "-w",
        tabs.WT_WINDOW,
        *clause,
    ]


def test_windows_terminal_is_looked_up_once_under_both_of_its_names(monkeypatch):
    """`wt.exe` on a normal install and `wt` on a shim; "" is every POSIX runner, which is
    why neither launcher may treat a missing terminal as a failure."""
    monkeypatch.setattr(tabs.shutil, "which", lambda name: "C:/wt.exe" if name == "wt" else None)
    assert tabs.find_terminal() == "C:/wt.exe"
    monkeypatch.setattr(tabs.shutil, "which", lambda _name: None)
    assert tabs.find_terminal() == ""
